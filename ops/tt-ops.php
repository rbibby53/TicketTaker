<?php
// tt-ops.php: the only thing TicketTaker's SSH key may run on a server (an sshd forced command).
//
// authorized_keys line (one line; `restrict` = no pty, no forwarding):
//   command="/usr/bin/php -d auto_prepend_file= /mnt/cache/appdata/tickettaker-ops/tt-ops.php",from="<app's address>",restrict ssh-ed25519 AAAA… tickettaker-ops
//
// Verbs (arguments are validated; payloads are base64url JSON; every reply is one JSON object):
//   ping                                     version + host
//   plex-health                              read-only: container, versions, sessions, log errors, reachability
//   plex-restart [TICKET]                    restart the Plex *server process* (s6), only if nobody is watching.
//                                            Never `docker restart`: on pms-docker:plexpass a container start installs
//                                            the newest beta, i.e. a restart would be an unplanned update.
//   plex-update [TICKET]                     run plex-beta-update.sh (its own idle check, snapshot and rollback)
//   site-list                                sites from sites.conf (name|domains|folder under the web root|description)
//   site-find SITE B64TEXT                   files in the site containing the text
//   site-preview SITE B64{file,find,replace[,all]}  unified diff of the replacement (nothing written); all = every occurrence in that one file
//   site-apply SITE B64{file,find,replace,sha,ref[,all]}   do it: journal copy, atomic write, lint, site-git commit
//   site-revert JOURNAL_ID                   undo an apply if the file hasn't changed since
//   site-errors SITE                         read-only: last 24 h of NPMplus access/error log for the site (no client IPs)
//   container-status [NAME]                  read-only: all containers, or one with its recent log problems (no IPs)
//   container-restart NAME [TICKET]          restart a container listed in restartable.conf (busy checks for SAB/qBittorrent)
//   server-health                            read-only: array, disks, temps, space, load, memory
//   downloads                                read-only: SABnzbd, qBittorrent, Sonarr/Radarr/Lidarr queues: stuck/failed items
//   deep-check                               read-only, weekly: SMART (live or Unraid's cache, never wakes disks), parity age,
//                                            backup ages, 7 days of container log errors, plugin updates, security scan,
//                                            certificates, CrowdSec, *arr health, Plex library scans
//   changelog B64{fields}                    GLaDOS only: add an entry to claude-tools/context/docs/README.md from FIXED fields
// Logs to syslog (tag tt-ops). Same file on every server; only sites.conf differs. Source: rbibby53/TicketTaker ops/.
declare(strict_types=1);

const OPS_VERSION = 1;
const BASE = __DIR__;
const JOURNAL = BASE . '/journal';
const PLEX = 'Plex-Media-Server';
const PMS = '/mnt/cache/appdata/Plex-Media-Server/Library/Application Support/Plex Media Server';
const UPDATER = '/mnt/cache/appdata/plex-beta-update/plex-beta-update.sh';
const UPDATER_STATE = '/mnt/cache/appdata/plex-beta-update/state';
const PLEX_LOCK = '/var/lock/plex-beta-update.lock';
const SITE_GIT = '/mnt/cache/appdata/site-git/site-git.sh';
// Local runs (no SSH) may point at a scratch copy for testing: TT_OPS_WWW / TT_OPS_SITES. Ignored over SSH.
define('LOCAL', getenv('SSH_ORIGINAL_COMMAND') === false);
define('WWW', (LOCAL && getenv('TT_OPS_WWW')) ? rtrim((string)getenv('TT_OPS_WWW'), '/') : '/mnt/cache/external_sites');
define('SITES_CONF', (LOCAL && getenv('TT_OPS_SITES')) ? (string)getenv('TT_OPS_SITES') : BASE . '/sites.conf');
define('JOURNAL_DIR', (LOCAL && getenv('TT_OPS_JOURNAL')) ? (string)getenv('TT_OPS_JOURNAL') : JOURNAL);
const EDIT_EXT = ['html', 'htm', 'php', 'json', 'md', 'txt'];
const SKIP_DIRS = ['node_modules', 'vendor', 'history', '_private', 'backups', 'backup', '.git', 'uploads', 'cache'];
const MAX_FILE = 2_000_000;
// requests from vulnerability scanners: excluded from a site's error report
const PROBE = '#(wp-|wordpress|xmlrpc|\.env|\.git|phpmyadmin|cgi-bin|/\.well-known/(?!acme)|\.aws|/vendor/|/actuator|/boaform|\.sql|\.bak|/admin\.php|/config\.|\.ya?ml$|serviceaccount|service-account|appsettings|credentials|secrets?\.|auth\.json|\.key$|id_rsa|\.pem$|/setup/|/install|\.DS_Store|/server-status|/console|/telescope|/debug|/info\.php|phpinfo|/_profiler)#i';

umask(022);
openlog('tt-ops', 0, LOG_USER);
// Plex writes local wall-clock times; PHP's CLI default is UTC
$tzlink = @readlink('/etc/localtime');
if ($tzlink && preg_match('#zoneinfo/(.+)$#', $tzlink, $m)) @date_default_timezone_set($m[1]);

function out(array $a): never
{
    echo json_encode($a + ['host' => gethostname(), 'v' => OPS_VERSION], JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_INVALID_UTF8_SUBSTITUTE), "\n";
    exit(0);
}

function fail(string $msg, array $extra = []): never
{
    out(['ok' => false, 'error' => $msg] + $extra);
}

function note(string $m): void
{
    syslog(LOG_INFO, $m);
}

function notify(string $subject, string $desc, string $level = 'normal'): void
{
    @exec('/usr/local/emhttp/webGui/scripts/notify -e ' . escapeshellarg('TicketTaker ops') . ' -s ' . escapeshellarg($subject)
        . ' -d ' . escapeshellarg($desc) . ' -i ' . escapeshellarg($level) . ' >/dev/null 2>&1');
}

function sh(string $cmd, ?int &$rc = null): string
{
    $o = [];
    exec($cmd . ' 2>&1', $o, $rc);
    return implode("\n", $o);
}

function b64json(string $s): array
{
    $raw = base64_decode(strtr($s, '-_', '+/'), true);
    $j = $raw === false ? null : json_decode($raw, true);
    if (!is_array($j)) fail('bad payload');
    return $j;
}

function ticket_ref(?string $s): string
{
    return ($s !== null && preg_match('/^[A-Z]{2,4}\d{7}$/', $s)) ? $s : '';
}

// ------------------------------------------------------------------ Plex

function plex_token(): string
{
    $x = @file_get_contents(PMS . '/Preferences.xml');
    if ($x && preg_match('/PlexOnlineToken="([^"]+)"/', $x, $m)) return $m[1];
    return '';
}

function http(string $url, array $headers = [], int $timeout = 10): array
{
    // curl when available: PHP's stream client waits ~8 s for qBittorrent to close a kept-alive connection
    if (function_exists('curl_init')) {
        $c = curl_init($url);
        curl_setopt_array($c, [CURLOPT_RETURNTRANSFER => true, CURLOPT_TIMEOUT => $timeout, CURLOPT_CONNECTTIMEOUT => 5,
            CURLOPT_HTTPHEADER => array_merge(['User-Agent: Mozilla/5.0 (TicketTaker ops)'], $headers),
            CURLOPT_FOLLOWLOCATION => false]);
        $body = curl_exec($c);
        $code = (int)curl_getinfo($c, CURLINFO_RESPONSE_CODE);
        return [$code, $body === false ? '' : (string)$body];
    }
    $ctx = stream_context_create(['http' => ['timeout' => $timeout, 'ignore_errors' => true,
        'header' => implode("\r\n", array_merge(['User-Agent: Mozilla/5.0 (TicketTaker ops)'], $headers))],
        'ssl' => ['verify_peer' => true]]);
    $body = @file_get_contents($url, false, $ctx);
    $code = 0;
    foreach ($http_response_header ?? [] as $h) if (preg_match('#^HTTP/\S+\s+(\d+)#', $h, $m)) $code = (int)$m[1];
    return [$code, $body === false ? '' : $body];
}

function plex_api(string $path): ?array
{
    $tok = plex_token();
    if ($tok === '') return null;
    [$code, $body] = http('http://127.0.0.1:32400' . $path, ['X-Plex-Token: ' . $tok, 'Accept: application/json']);
    return $code === 200 ? json_decode($body, true) : null;
}

function plex_busy(): array
{
    $s = plex_api('/status/sessions');
    $t = plex_api('/transcode/sessions');
    if ($s === null || $t === null) return ['known' => false, 'sessions' => null, 'transcodes' => null];
    return ['known' => true, 'sessions' => (int)($s['MediaContainer']['size'] ?? 0),
            'transcodes' => (int)($t['MediaContainer']['size'] ?? 0)];
}

function plex_public_url(): string
{
    return gethostname() === 'Wheatley' ? 'https://plex.bibby.cloud/identity' : 'https://plex.bibby.dev/identity';
}

function plex_log_errors(): array
{
    $f = PMS . '/Logs/Plex Media Server.log';
    $size = @filesize($f);
    if (!$size) return ['count' => 0, 'recent' => [], 'window' => ''];
    $h = fopen($f, 'r');
    fseek($h, max(0, $size - 600_000));
    $lines = explode("\n", (string)stream_get_contents($h));
    fclose($h);
    // only the last hour: older errors are history (and some, like retries to a friend's server, are constant noise)
    $since = time() - 3600;
    $errs = [];
    foreach ($lines as $l) {
        if (!str_contains($l, ' ERROR - ')) continue;
        $ts = strtotime(substr($l, 0, 21));
        if ($ts !== false && $ts >= $since) $errs[] = $l;
    }
    $groups = [];
    foreach ($errs as $l) {
        $msg = trim(substr($l, strpos($l, ' ERROR - ') + 9));
        $key = preg_replace('/\d+/', '#', $msg);
        $groups[$key] = ['msg' => mb_substr($msg, 0, 240), 'n' => ($groups[$key]['n'] ?? 0) + 1, 'last' => substr($l, 0, 24)];
    }
    usort($groups, fn($a, $b) => $b['n'] <=> $a['n']);
    return ['count' => count($errs), 'distinct' => count($groups), 'recent' => array_slice($groups, 0, 6),
            'window' => 'last hour'];
}

function plex_health(): never
{
    $insp = trim(sh('docker inspect -f ' . escapeshellarg('{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}|{{.State.StartedAt}}') . ' ' . PLEX));
    [$state, $health, $started] = array_pad(explode('|', $insp), 3, '');
    $installed = trim(sh('docker exec ' . PLEX . ' dpkg-query -W -f=\'${Version}\' plexmediaserver'));
    $tok = plex_token();
    $newest = '';
    if ($tok !== '') {
        [$c, $x] = http('https://api.plex.tv/downloads/details/5?' . http_build_query(['build' => 'linux-x86_64',
            'channel' => 8, 'distro' => 'debian', 'X-Plex-Token' => $tok]), [], 20);
        if ($c === 200 && preg_match('/Release[^>]*version="([^"]+)"/', $x, $m)) $newest = $m[1];
    }
    $held = trim((string)@file_get_contents(UPDATER_STATE . '/bad-version'));
    [$lc] = http('http://127.0.0.1:32400/identity', [], 5);
    [$pc] = http(plex_public_url(), [], 10);
    $busy = plex_busy();
    $errors = plex_log_errors();
    $last = @file_get_contents(UPDATER_STATE . '/last-run.log');
    $findings = [];
    if ($state !== 'running') $findings[] = "The Plex container is $state.";
    elseif ($health && $health !== 'healthy') $findings[] = "The Plex container reports '$health'.";
    if ($lc !== 200) $findings[] = "Plex doesn't answer locally (HTTP $lc).";
    if ($lc === 200 && $pc !== 200) $findings[] = "Plex works locally but not through " . parse_url(plex_public_url(), PHP_URL_HOST) . " (HTTP $pc).";
    $update = $newest && $installed && $newest !== $installed && $newest !== $held;
    if ($update) $findings[] = "A newer PlexPass beta is available: $installed → $newest.";
    if ($errors['count'] > 0) $findings[] = "{$errors['count']} error line(s) in the last hour of the Plex log ({$errors['distinct']} kind(s); the most frequent: " . ($errors['recent'][0]['msg'] ?? '') . ").";
    if (!$findings) $findings[] = 'Plex looks healthy: running, reachable, up to date, no errors in the recent log.';
    out(['ok' => true, 'container' => $state, 'health' => $health, 'started' => $started, 'installed' => $installed,
         'newest_beta' => $newest, 'held_back' => $held, 'update_available' => $update, 'local_http' => $lc,
         'public_http' => $pc, 'busy' => $busy, 'errors' => $errors,
         'last_update_run' => $last ? array_slice(array_filter(explode("\n", $last)), -4) : [],
         'findings' => $findings]);
}

function plex_restart(string $ref): never
{
    $lock = fopen(PLEX_LOCK, 'c');
    if (!$lock || !flock($lock, LOCK_EX | LOCK_NB)) fail('The Plex updater is running right now; try again in a few minutes.');
    $busy = plex_busy();
    if (!$busy['known']) fail("Can't tell whether anyone is watching (Plex API unreachable); not restarting. Check the container.");
    if ($busy['sessions'] > 0 || $busy['transcodes'] > 0)
        fail("Someone is watching ({$busy['sessions']} stream(s), {$busy['transcodes']} transcode(s)); not restarting.", ['busy' => $busy]);
    $svc = '/var/run/s6/services/plex';
    note("restarting the Plex server process" . ($ref ? " for $ref" : ''));
    $log = sh('docker exec ' . PLEX . " s6-svc -wD -T 90000 -d $svc") . "\n" . sh('docker exec ' . PLEX . " s6-svc -u $svc");
    $t0 = time();
    $ok = false;
    while (time() - $t0 < 300) {
        sleep(5);
        [$c] = http('http://127.0.0.1:32400/identity', [], 5);
        if ($c === 200) { $ok = true; break; }
    }
    $secs = time() - $t0;
    if (!$ok) {
        notify('Plex restart: problem', "Plex didn't come back within 5 minutes after a restart from TicketTaker $ref.", 'alert');
        fail("Plex didn't answer within 5 minutes after the restart.", ['log' => mb_substr($log, 0, 2000)]);
    }
    notify('Plex restarted', "Plex server process restarted from TicketTaker $ref; answering again after {$secs}s.");
    out(['ok' => true, 'seconds' => $secs, 'message' => "Plex restarted and answering again after {$secs} s (same version, no update)."]);
}

function plex_update(string $ref): never
{
    note('running plex-beta-update' . ($ref ? " for $ref" : ''));
    $o = sh(escapeshellarg(UPDATER), $rc);
    $log = trim((string)@file_get_contents(UPDATER_STATE . '/last-run.log')) ?: $o;
    out(['ok' => $rc === 0, 'exit' => $rc, 'log' => mb_substr($log, -4000),
         'message' => $rc === 0 ? (trim((string)strrchr("\n" . $log, "\n")) ?: 'Updater finished.') : 'The updater reported a problem (see log).']);
}

// ------------------------------------------------------------------ sites

function sites(): array
{
    $list = [];
    foreach (@file(SITES_CONF, FILE_IGNORE_NEW_LINES) ?: [] as $l) {
        $l = trim($l);
        if ($l === '' || $l[0] === '#') continue;
        [$name, $domains, $folder, $desc] = array_map('trim', array_pad(explode('|', $l), 4, ''));
        if (!preg_match('/^[a-z0-9-]{1,40}$/', $name) || !preg_match('#^[A-Za-z0-9_./-]+$#', $folder) || str_contains($folder, '..')) continue;
        $list[$name] = ['name' => $name, 'domains' => preg_split('/[\s,]+/', $domains, -1, PREG_SPLIT_NO_EMPTY), 'folder' => $folder,
                         'description' => mb_substr($desc, 0, 160)];
    }
    return $list;
}

function site(string $name): array
{
    $s = sites()[$name] ?? null;
    if (!$s) fail("Unknown site '$name'.");
    $root = realpath(WWW . '/' . $s['folder']);
    if (!$root || !str_starts_with($root, WWW . '/')) fail('Site folder is missing.');
    return $s + ['root' => $root];
}

function editable(string $root, string $rel): string
{
    if ($rel === '' || str_contains($rel, '..') || str_starts_with($rel, '/') || !preg_match('#^[A-Za-z0-9_./ -]+$#', $rel)) fail('Bad file name.');
    $path = realpath("$root/$rel");
    if (!$path || !str_starts_with($path, $root . '/') || !is_file($path)) fail("No such file: $rel");
    $ext = strtolower(pathinfo($path, PATHINFO_EXTENSION));
    if (!in_array($ext, EDIT_EXT, true)) fail("Only text pages can be edited here (.$ext isn't one).");
    foreach (explode('/', substr($path, strlen($root) + 1)) as $part) if (in_array(strtolower($part), SKIP_DIRS, true)) fail('That folder is off limits.');
    if (filesize($path) > MAX_FILE) fail('File too large.');
    return $path;
}

function site_files(string $root): \Generator
{
    $it = new RecursiveIteratorIterator(new RecursiveCallbackFilterIterator(
        new RecursiveDirectoryIterator($root, FilesystemIterator::SKIP_DOTS),
        fn($f) => !($f->isDir() && (in_array(strtolower($f->getFilename()), SKIP_DIRS, true) || $f->getFilename()[0] === '.'))
            && !$f->isLink()));
    $n = 0;
    foreach ($it as $f) {
        if (++$n > 20000) break;
        if (!$f->isFile() || $f->getSize() > MAX_FILE) continue;
        if (!in_array(strtolower($f->getExtension()), EDIT_EXT, true)) continue;
        yield $f->getPathname();
    }
}

function site_find(string $name, string $b64): never
{
    $s = site($name);
    $text = (string)(b64json($b64)['text'] ?? '');
    if (mb_strlen($text) < 3 || mb_strlen($text) > 400) fail('Search text must be 3-400 characters.');
    $hits = [];
    foreach (site_files($s['root']) as $p) {
        $c = (string)file_get_contents($p);
        $n = substr_count($c, $text);
        if (!$n) continue;
        $i = strpos($c, $text);
        $ctx = substr($c, max(0, $i - 80), strlen($text) + 160);
        $hits[] = ['file' => substr($p, strlen($s['root']) + 1), 'count' => $n, 'context' => preg_replace('/\s+/', ' ', $ctx)];
        if (count($hits) >= 20) break;
    }
    out(['ok' => true, 'site' => $name, 'matches' => $hits]);
}

function plan(array $s, array $p): array
{
    $path = editable($s['root'], (string)($p['file'] ?? ''));
    $find = (string)($p['find'] ?? '');
    $replace = (string)($p['replace'] ?? '');
    if (mb_strlen($find) < 2 || mb_strlen($find) > 2000 || mb_strlen($replace) > 4000) fail('Find/replace text has a bad length.');
    if ($find === $replace) fail('Nothing would change.');
    $old = (string)file_get_contents($path);
    $n = substr_count($old, $find);
    $all = !empty($p['all']);  // "every place in this file" (still one file, still shown as a diff first)
    if ($n === 0) fail('That text is not in the file (it may have changed).');
    if ($n > 1 && !$all) fail("That text appears $n times in this file; choose \"every place in this file\" or make it more specific.");
    if ($n > 50) fail("That text appears $n times; too many for a small edit.");
    $new = str_replace($find, $replace, $old);
    $tmp = tempnam(sys_get_temp_dir(), 'tt');
    file_put_contents($tmp, $new);
    $rel = substr($path, strlen($s['root']) + 1);
    $diff = sh('diff -u --label ' . escapeshellarg("a/$rel") . ' --label ' . escapeshellarg("b/$rel") . ' ' . escapeshellarg($path) . ' ' . escapeshellarg($tmp));
    unlink($tmp);
    return [$path, $rel, $old, $new, $diff];
}

function site_preview(string $name, string $b64): never
{
    $s = site($name);
    [$path, $rel, $old, , $diff] = plan($s, b64json($b64));
    out(['ok' => true, 'site' => $name, 'file' => $rel, 'sha' => hash('sha256', $old), 'count' => substr_count($old, (string)(b64json($b64)['find'] ?? '')),
         'diff' => mb_substr($diff, 0, 20000)]);
}

function lint(string $path, string $content): ?string
{
    $ext = strtolower(pathinfo($path, PATHINFO_EXTENSION));
    if ($ext === 'json' && json_decode($content) === null && json_last_error() !== JSON_ERROR_NONE) return 'the result is not valid JSON';
    if ($ext === 'php') {
        $tmp = tempnam(sys_get_temp_dir(), 'ttl') . '.php';
        file_put_contents($tmp, $content);
        $o = sh('/usr/bin/php -d auto_prepend_file= -l ' . escapeshellarg($tmp), $rc);
        unlink($tmp);
        if ($rc !== 0) return 'PHP syntax check failed: ' . mb_substr($o, 0, 300);
    }
    return null;
}

function write_like(string $path, string $content): void
{
    $st = stat($path);
    $tmp = dirname($path) . '/.tt-' . bin2hex(random_bytes(4));
    if (file_put_contents($tmp, $content) === false) fail('Could not write the file.');
    chmod($tmp, $st['mode'] & 0777);
    @chown($tmp, $st['uid']);
    @chgrp($tmp, $st['gid']);
    if (!rename($tmp, $path)) { @unlink($tmp); fail('Could not replace the file.'); }
}

function git_site(string $folder): ?string
{
    if (!is_executable(SITE_GIT)) return null;
    $best = null;
    foreach (explode("\n", sh(escapeshellarg(SITE_GIT) . ' --list')) as $g) {
        $g = trim($g);
        if ($g !== '' && ($folder === $g || str_starts_with($folder, "$g/")) && strlen($g) > strlen((string)$best)) $best = $g;
    }
    return $best;
}

function commit(array $s, string $rel, string $msg): bool
{
    $g = git_site($s['folder']);
    if ($g === null) return false;
    $inRepo = ltrim(substr($s['folder'] . '/' . $rel, strlen($g)), '/');
    sh(escapeshellarg(SITE_GIT) . ' ' . escapeshellarg($g) . ' add -- ' . escapeshellarg($inRepo), $rc1);
    sh(escapeshellarg(SITE_GIT) . ' ' . escapeshellarg($g) . ' commit -q -m ' . escapeshellarg($msg) . ' -- ' . escapeshellarg($inRepo), $rc2);
    return $rc1 === 0 && $rc2 === 0;
}

function site_apply(string $name, string $b64): never
{
    $s = site($name);
    $p = b64json($b64);
    [$path, $rel, $old, $new, $diff] = plan($s, $p);
    if (!hash_equals(hash('sha256', $old), (string)($p['sha'] ?? ''))) fail('The file changed since the preview. Preview again.');
    if ($err = lint($path, $new)) fail("Not applied: $err.");
    $ref = ticket_ref($p['ref'] ?? null);
    $id = date('Ymd-His') . '-' . bin2hex(random_bytes(3));
    $dir = JOURNAL_DIR . "/$id";
    if (!@mkdir($dir, 0700, true)) fail('Could not create the journal entry.');
    file_put_contents("$dir/original", $old);
    write_like($path, $new);
    $git = commit($s, $rel, "TicketTaker" . ($ref ? " $ref" : '') . ": edit $rel");
    file_put_contents("$dir/meta.json", json_encode(['site' => $name, 'file' => $rel, 'path' => $path, 'ref' => $ref,
        'sha_before' => hash('sha256', $old), 'sha_after' => hash('sha256', $new), 'at' => date('c'), 'git' => $git], JSON_UNESCAPED_SLASHES));
    note("site edit $id: $name $rel" . ($ref ? " ($ref)" : ''));
    notify('Site edited', "$name: $rel changed from TicketTaker" . ($ref ? " $ref" : '') . " (undo id $id).");
    out(['ok' => true, 'site' => $name, 'file' => $rel, 'journal' => $id, 'git' => $git, 'diff' => mb_substr($diff, 0, 20000)]);
}

function tail_lines(string $file, int $bytes): array
{
    $size = @filesize($file);
    if (!$size) return [];
    $h = @fopen($file, 'r');
    if (!$h) return [];
    fseek($h, max(0, $size - $bytes));
    $lines = explode("\n", (string)stream_get_contents($h));
    fclose($h);
    if ($size > $bytes) array_shift($lines);  // first line is probably cut
    return $lines;
}

function site_errors(string $name): never
{
    // Read-only: the last 24 h of NPMplus's logs for this site's domains. Client IPs are not returned.
    $s = site($name);
    $logs = '/mnt/cache/appdata/npmplus/data/nginx/logs';
    $domains = array_map('strtolower', $s['domains']);
    $since = time() - 86400;
    $status = ['2xx' => 0, '3xx' => 0, '4xx' => 0, '5xx' => 0];
    $paths4 = [];
    $last5 = [];
    $probes = 0;
    $own = 0;
    foreach (tail_lines("$logs/access.log", 12_000_000) as $l) {
        if (!preg_match('#^\[([^\]]+)\] (\S+) (\S+) \S+ "([A-Z]+) (\S+)[^"]*" (\d{3})#', $l, $m)) continue;
        if (!in_array(strtolower($m[2]), $domains, true)) continue;
        $ts = strtotime(str_replace('/', ' ', preg_replace('#^(\d+)/(\w+)/(\d+):#', '$1 $2 $3 ', $m[1])));
        if ($ts !== false && $ts < $since) continue;
        $code = (int)$m[6];
        // The server's own requests (404 tests, health checks) aren't visitors. 5xx still count: broken is broken.
        if ($code < 500 && in_array($m[3], ['127.0.0.1', '::1'], true)) { $own++; continue; }
        $status[intdiv($code, 100) . 'xx'] = ($status[intdiv($code, 100) . 'xx'] ?? 0) + 1;
        $path = mb_substr(strtok($m[5], '?'), 0, 160);
        // bot scanners (WordPress, .env, .git, …) and deliberate blocks are noise, not site problems
        if ($code === 403 || $code === 444 || preg_match(PROBE, $path)) { $probes++; continue; }
        if ($code >= 400 && $code < 500) $paths4["$code $path"] = ($paths4["$code $path"] ?? 0) + 1;
        if ($code >= 500) $last5[] = "{$m[1]} {$m[4]} $path → $code";
    }
    arsort($paths4);
    $errs = [];
    foreach (tail_lines("$logs/error.log", 4_000_000) as $l) {
        if (!preg_match('#\[(error|crit|alert|emerg|warn)\]#', $l)) continue;
        if (stripos($l, 'crowdsec') !== false || stripos($l, 'forbidden by rule') !== false) continue;  // blocked bots
        $hit = false;
        foreach ($domains as $d) if (stripos($l, 'host: "' . $d . '"') !== false || stripos($l, "server: $d,") !== false) $hit = true;
        if (!$hit) continue;
        $ts = strtotime(substr($l, 0, 19));
        if ($ts !== false && $ts < $since) continue;
        $l = preg_replace(['/\b\d{1,3}(\.\d{1,3}){3}\b/', '/\b[0-9a-f]{1,4}(:[0-9a-f]{0,4}){2,7}\b/i'], '…', $l);  // no IPs
        $errs[] = mb_substr(preg_replace('/^\S+ \S+ \[(\w+)\] \d+#\d+: \*\d+ /', '$1: ', $l), 0, 300);
    }
    $top4 = [];
    foreach (array_slice($paths4, 0, 8, true) as $k => $n) $top4[] = "{$n}× {$k}";
    $findings = [];
    if ($status['5xx']) $findings[] = "{$status['5xx']} server error(s) (5xx) in the last 24 h.";
    if ($errs) $findings[] = count($errs) . " nginx error log line(s) for this site in the last 24 h.";
    if ($paths4) $findings[] = array_sum($paths4) . " not-found / client error(s), excluding bot probes.";
    if (!$findings) $findings[] = 'No errors for this site in the last 24 h (bot probes excluded).';
    out(['ok' => true, 'site' => $name, 'domains' => $domains, 'window' => 'last 24 h', 'status' => $status,
         'blocked_probes' => $probes, 'own_requests' => $own, 'top_4xx' => $top4, 'recent_5xx' => array_slice($last5, -8),
         'error_log' => array_slice($errs, -8), 'findings' => $findings]);
}

// ------------------------------------------------------------------ containers, server, downloads

const CONTAINER_RE = '/^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/';

function no_ips(string $s): string
{
    // IPv4, and IPv6 (5+ groups or a :: abbreviation, so clock times like 05:00:00 survive)
    return preg_replace(['/\b\d{1,3}(\.\d{1,3}){3}\b/', '/\b(?:[0-9a-f]{1,4}:){5,7}[0-9a-f]{1,4}\b/i', '/(?<![\w:])[0-9a-f]{0,4}(?::[0-9a-f]{0,4})*::[0-9a-f:]*[0-9a-f](?![\w:])/i'], '…', $s);
}

function restartable(): array
{
    // restartable.conf: name|busy check (none, sabnzbd, qbittorrent). Anything not listed can't be restarted.
    $out = [];
    foreach (@file(BASE . '/restartable.conf', FILE_IGNORE_NEW_LINES) ?: [] as $l) {
        $l = trim($l);
        if ($l === '' || $l[0] === '#') continue;
        [$n, $chk] = array_map('trim', array_pad(explode('|', $l), 2, 'none'));
        if (preg_match(CONTAINER_RE, $n)) $out[$n] = in_array($chk, ['none', 'sabnzbd', 'qbittorrent'], true) ? $chk : 'none';
    }
    return $out;
}

function containers(): array
{
    $fmt = '{{.Name}}|{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}|{{.RestartCount}}|{{.State.StartedAt}}|{{.Config.Image}}';
    $ids = trim(sh('docker ps -aq'));
    if ($ids === '') return [];
    $list = [];
    foreach (explode("\n", sh('docker inspect -f ' . escapeshellarg($fmt) . ' ' . implode(' ', array_map('escapeshellarg', explode("\n", $ids))))) as $l) {
        [$n, $st, $h, $rc, $started, $img] = array_pad(explode('|', $l), 6, '');
        $n = ltrim($n, '/');
        if ($n !== '') $list[$n] = ['name' => $n, 'state' => $st, 'health' => $h, 'restarts' => (int)$rc,
                                     'started' => substr($started, 0, 19), 'image' => $img];
    }
    ksort($list, SORT_FLAG_CASE | SORT_STRING);
    return $list;
}

function container_status(?string $name): never
{
    $all = containers();
    $rs = restartable();
    if ($name === null) {
        $bad = array_values(array_filter($all, fn($c) => $c['state'] !== 'running' || ($c['health'] && $c['health'] !== 'healthy')));
        out(['ok' => true, 'containers' => array_values(array_map(fn($c) => $c + ['restartable' => isset($rs[$c['name']])], $all)),
             'problems' => array_map(fn($c) => "{$c['name']}: {$c['state']}" . ($c['health'] ? " ({$c['health']})" : ''), $bad)]);
    }
    if (!preg_match(CONTAINER_RE, $name) || !isset($all[$name])) fail("No container called '$name' here.");
    $c = $all[$name];
    $raw = sh('docker logs --since 6h --tail 600 ' . escapeshellarg($name));
    $lines = array_values(array_filter(explode("\n", $raw), 'strlen'));
    $issues = array_values(array_filter($lines, fn($l) => preg_match('/\b(error|exception|fatal|fail(ed|ure)?|critical|warn(ing)?)\b/i', $l)));
    out(['ok' => true, 'container' => $c + ['restartable' => isset($rs[$name])], 'log_issue_count' => count($issues),
         'log_issues' => array_map(fn($l) => mb_substr(no_ips($l), 0, 300), array_slice($issues, -8)),
         'log_tail' => array_map(fn($l) => mb_substr(no_ips($l), 0, 300), array_slice($lines, -5)), 'window' => 'last 6 h']);
}

function sab_api(string $mode, array $extra = []): ?array
{
    // only the [misc] section: the [servers] subsections also have "port" keys (NNTP 563)
    $ini = [];
    $in = false;
    foreach (@file('/mnt/cache/appdata/sabnzbd/sabnzbd.ini', FILE_IGNORE_NEW_LINES) ?: [] as $l) {
        if (preg_match('/^\[+([^\]]+)\]+/', trim($l), $m)) { $in = $m[1] === 'misc'; continue; }
        if ($in && preg_match('/^\s*(\w+)\s*=\s*(.*)$/', $l, $m)) $ini[$m[1]] = trim($m[2]);
    }
    if (empty($ini['api_key'])) return null;
    $port = (int)($ini['port'] ?? 8080);
    [$c, $b] = http("http://127.0.0.1:$port/api?" . http_build_query(['mode' => $mode, 'output' => 'json', 'apikey' => trim($ini['api_key'])] + $extra), [], 10);
    return $c === 200 ? json_decode($b, true) : null;
}

function qbit_api(string $path): ?array
{
    [$c, $b] = http("http://127.0.0.1:8086$path", [], 10);
    return $c === 200 ? json_decode($b, true) : null;
}

function arr_api(string $app, string $path): ?array
{
    $x = @file_get_contents("/mnt/cache/appdata/$app/config.xml");
    if (!$x || !preg_match('#<ApiKey>([^<]+)</ApiKey>#', $x, $k) || !preg_match('#<Port>(\d+)</Port>#', $x, $p)) return null;
    $base = preg_match('#<UrlBase>([^<]*)</UrlBase>#', $x, $u) ? rtrim($u[1], '/') : '';
    [$c, $b] = http("http://127.0.0.1:{$p[1]}$base$path", ['X-Api-Key: ' . $k[1]], 15);
    return $c === 200 ? json_decode($b, true) : null;
}

function sab_busy(): bool
{
    $q = sab_api('queue');
    return $q !== null && !($q['queue']['paused'] ?? false) && (int)($q['queue']['noofslots'] ?? 0) > 0
        && (float)($q['queue']['kbpersec'] ?? 0) > 0;
}

function qbit_busy(): bool
{
    $t = qbit_api('/api/v2/transfer/info');
    return $t !== null && (int)($t['dl_info_speed'] ?? 0) > 50_000;
}

function downloads(): never
{
    $out = ['ok' => true, 'findings' => []];
    if (is_file('/mnt/cache/appdata/sabnzbd/sabnzbd.ini')) {
        $q = sab_api('queue');
        $h = sab_api('history', ['limit' => 5, 'failed_only' => 1]);
        if ($q) {
            $slots = array_map(fn($s) => mb_substr($s['filename'], 0, 90) . " ({$s['percentage']}%, {$s['timeleft']} left)", array_slice($q['queue']['slots'] ?? [], 0, 5));
            $out['sabnzbd'] = ['status' => $q['queue']['status'] ?? '', 'speed' => $q['queue']['speed'] ?? '', 'items' => (int)($q['queue']['noofslots'] ?? 0),
                               'paused' => (bool)($q['queue']['paused'] ?? false), 'top' => $slots,
                               'recent_failures' => array_map(fn($s) => mb_substr($s['name'], 0, 90) . ': ' . mb_substr((string)$s['fail_message'], 0, 140), $h['history']['slots'] ?? [])];
            if ($out['sabnzbd']['paused']) $out['findings'][] = 'SABnzbd is paused.';
            if ($out['sabnzbd']['recent_failures']) $out['findings'][] = count($out['sabnzbd']['recent_failures']) . ' recent failed SABnzbd download(s).';
        } else $out['findings'][] = 'SABnzbd did not answer.';
    }
    if (trim(sh('docker ps -q -f name=^binhex-qbittorrentvpn$')) !== '') {
        $tr = qbit_api('/api/v2/transfer/info');
        $tor = qbit_api('/api/v2/torrents/info?filter=active') ?? [];
        $stalled = qbit_api('/api/v2/torrents/info?filter=stalled_downloading') ?? [];
        $err = qbit_api('/api/v2/torrents/info?filter=errored') ?? [];
        if ($tr !== null) {
            $out['qbittorrent'] = ['download_speed_kb' => intdiv((int)($tr['dl_info_speed'] ?? 0), 1024), 'connection' => $tr['connection_status'] ?? '',
                                   'active' => count($tor), 'stalled' => count($stalled), 'errored' => count($err),
                                   'stalled_top' => array_map(fn($t) => mb_substr($t['name'], 0, 90) . ' (' . round(($t['progress'] ?? 0) * 100) . '%)', array_slice($stalled, 0, 5))];
            if (($tr['connection_status'] ?? '') !== 'connected') $out['findings'][] = 'qBittorrent connection status: ' . ($tr['connection_status'] ?? 'unknown') . ' (VPN?).';
            if ($err) $out['findings'][] = count($err) . ' errored torrent(s).';
            if (count($stalled) > 5) $out['findings'][] = count($stalled) . ' stalled torrents.';
        } else $out['findings'][] = 'qBittorrent did not answer.';
    }
    foreach (['sonarr' => '/api/v3/queue?pageSize=100', 'radarr' => '/api/v3/queue?pageSize=100', 'lidarr' => '/api/v1/queue?pageSize=100'] as $app => $path) {
        if (!is_file("/mnt/cache/appdata/$app/config.xml")) continue;
        $q = arr_api($app, $path);
        if ($q === null) { $out['findings'][] = "$app did not answer."; continue; }
        $stuck = [];
        foreach ($q['records'] ?? [] as $r) {
            if (($r['trackedDownloadStatus'] ?? 'ok') === 'ok' && ($r['trackedDownloadState'] ?? '') !== 'importBlocked') continue;
            $msg = $r['statusMessages'][0]['messages'][0] ?? ($r['errorMessage'] ?? $r['trackedDownloadState'] ?? '');
            $stuck[] = mb_substr($r['title'] ?? '?', 0, 90) . ': ' . mb_substr((string)$msg, 0, 140);
        }
        $out[$app] = ['queue' => (int)($q['totalRecords'] ?? 0), 'needs_attention' => count($stuck), 'stuck' => array_slice($stuck, 0, 8)];
        if ($stuck) $out['findings'][] = "$app: " . count($stuck) . ' queue item(s) need attention.';
    }
    if (!$out['findings']) $out['findings'][] = 'Downloads look normal: nothing stuck, failed or paused.';
    out($out);
}

function server_health(): never
{
    $var = @parse_ini_file('/var/local/emhttp/var.ini') ?: [];
    $disks = @parse_ini_file('/var/local/emhttp/disks.ini', true) ?: [];
    $list = [];
    $findings = [];
    foreach ($disks as $id => $d) {
        $status = (string)($d['status'] ?? '');
        if ($status === '' || str_starts_with($status, 'DISK_NP')) continue;  // empty slots (e.g. the unused parity2) are not failures
        $size = (float)($d['fsSize'] ?? 0);
        $pct = $size > 0 ? round(100 * (float)($d['fsUsed'] ?? 0) / $size) : null;
        $temp = is_numeric($d['temp'] ?? null) ? (int)$d['temp'] : null;
        $list[] = ['name' => $d['name'] ?? $id, 'type' => $d['type'] ?? '', 'status' => $status, 'temp_c' => $temp,
                   'used_pct' => $pct, 'errors' => (int)($d['numErrors'] ?? 0), 'spun_down' => ($d['spundown'] ?? '0') === '1'];
        if ($status !== 'DISK_OK') $findings[] = "{$d['name']}: $status.";
        if ($temp !== null && $temp >= 50) $findings[] = "{$d['name']} is hot ({$temp} °C).";
        if ((int)($d['numErrors'] ?? 0) > 0) $findings[] = "{$d['name']} has {$d['numErrors']} read/write error(s).";
        if ($pct !== null && $pct >= 95 && ($d['type'] ?? '') !== 'Parity') $findings[] = "{$d['name']} is {$pct}% full.";
    }
    $df = [];
    foreach (['/mnt/cache', '/mnt/user'] as $m) {
        $t = @disk_total_space($m);
        $f = @disk_free_space($m);
        if ($t) $df[$m] = ['size_gb' => round($t / 1e9), 'free_gb' => round($f / 1e9), 'used_pct' => round(100 * (1 - $f / $t))];
        if ($t && $f / $t < 0.08) $findings[] = "$m is " . round(100 * (1 - $f / $t)) . '% full.';
    }
    $resync = (int)($var['mdResync'] ?? 0) > 0;
    if (($var['mdState'] ?? '') !== 'STARTED') $findings[] = 'The array is ' . ($var['mdState'] ?? 'unknown') . '.';
    if ($resync) $findings[] = 'A parity ' . ($var['mdResyncAction'] ?? 'operation') . ' is running (' . round(100 * (int)$var['mdResyncPos'] / max(1, (int)$var['mdResyncSize'])) . '%).';
    $load = sys_getloadavg();
    $mem = [];
    foreach (@file('/proc/meminfo') ?: [] as $l) if (preg_match('/^(MemTotal|MemAvailable):\s+(\d+)/', $l, $m)) $mem[$m[1]] = (int)$m[2];
    $up = (int)(float)explode(' ', (string)@file_get_contents('/proc/uptime'))[0];
    if (!$findings) $findings[] = 'Server looks healthy: array started, disks OK, no errors, space fine.';
    out(['ok' => true, 'array' => ['state' => $var['mdState'] ?? '', 'parity_operation_running' => $resync,
                                   'last_parity_sync' => isset($var['sbSynced']) ? date('Y-m-d', (int)$var['sbSynced']) : ''],
         'disks' => $list, 'space' => $df, 'load' => array_map(fn($x) => round($x, 2), $load),
         'memory_gb' => ['total' => round(($mem['MemTotal'] ?? 0) / 1048576, 1), 'available' => round(($mem['MemAvailable'] ?? 0) / 1048576, 1)],
         'uptime_days' => round($up / 86400, 1), 'findings' => $findings]);
}

function container_restart(string $name, string $ref): never
{
    $rs = restartable();
    if (!preg_match(CONTAINER_RE, $name) || !isset($rs[$name])) fail("$name is not on this server's restart list (restartable.conf).");
    if (!isset(containers()[$name])) fail("No container called '$name' here.");
    if ($rs[$name] === 'sabnzbd' && sab_busy()) fail('SABnzbd is downloading right now; not restarting.');
    if ($rs[$name] === 'qbittorrent' && qbit_busy()) fail('qBittorrent is downloading right now; not restarting.');
    note("restarting container $name" . ($ref ? " for $ref" : ''));
    $log = sh('docker restart -t 60 ' . escapeshellarg($name), $rc);
    if ($rc !== 0) fail("docker restart failed: " . mb_substr($log, 0, 300));
    $t0 = time();
    $state = '';
    while (time() - $t0 < 180) {
        sleep(3);
        $c = containers()[$name] ?? [];
        $state = ($c['state'] ?? '') . ($c['health'] ? "/{$c['health']}" : '');
        if (($c['state'] ?? '') === 'running' && (!$c['health'] || $c['health'] === 'healthy')) break;
    }
    $secs = time() - $t0;
    $ok = str_starts_with($state, 'running') && !str_contains($state, 'unhealthy') && !str_contains($state, 'starting');
    notify($ok ? "$name restarted" : "$name restart: problem", "Restarted from TicketTaker" . ($ref ? " $ref" : '') . "; now $state after {$secs}s.", $ok ? 'normal' : 'alert');
    out(['ok' => $ok, 'container' => $name, 'state' => $state, 'seconds' => $secs,
         'message' => $ok ? "$name restarted and is $state again after {$secs} s." : "$name is $state after {$secs} s; check it.",
         'error' => $ok ? null : "$name is $state after {$secs} s."]);
}

// ------------------------------------------------------------------ weekly deep check (read-only)

// container log lines that are known, harmless noise (lower-case substrings)
const LOG_NOISE = ["rss sync didn't cover", 'retrying in 15 seconds', 'browser handle read', 'no recaptcha site key',
                   'unable to parse file', 'certificate verify', 'tba title', 'access forbidden by rule', 'crowdsec',
                   'aborted connection', 'limiting requests'];  // limiting requests = nginx rate limit doing its job

function days_since(int $ts): ?float
{
    return $ts > 0 ? round((time() - $ts) / 86400, 1) : null;
}

function newest_in(string $dir, string $pattern = '*'): ?int
{
    $best = 0;
    foreach (glob(rtrim($dir, '/') . '/' . $pattern, GLOB_NOSORT) ?: [] as $p) $best = max($best, (int)@filemtime($p));
    return $best ?: null;
}

function smart_report(): array
{
    $disks = @parse_ini_file('/var/local/emhttp/disks.ini', true) ?: [];
    $out = [];
    foreach ($disks as $id => $d) {
        $dev = trim((string)($d['device'] ?? ''));
        $name = (string)($d['name'] ?? $id);
        if ($dev === '' || !preg_match('/^(sd[a-z]+|nvme\d+n\d+)$/', $dev)) continue;
        $j = json_decode(sh('smartctl -n standby -H -A -j /dev/' . $dev), true) ?: [];
        $r = ['name' => $name, 'device' => $dev, 'source' => 'live'];
        $attr = [];
        if (($j['smartctl']['exit_status'] ?? 0) & 2 || empty($j['smart_status'])) {
            // asleep: use the copy Unraid saved when it last spun up (never wake a disk for this)
            $r['source'] = 'cache';
            $txt = (string)@file_get_contents("/var/local/emhttp/smart/$name");
            foreach (['Reallocated_Sector_Ct' => 'reallocated', 'Current_Pending_Sector' => 'pending',
                      'Offline_Uncorrectable' => 'offline_uncorrectable', 'UDMA_CRC_Error_Count' => 'crc',
                      'Reported_Uncorrect' => 'reported_uncorrect'] as $k => $v)
                if (preg_match("/\\b$k\\b.*?(\\d+)\\s*$/m", $txt, $m)) $attr[$v] = (int)$m[1];
            if (preg_match('/Media and Data Integrity Errors:\s+(\d+)/', $txt, $m)) $attr['media_errors'] = (int)$m[1];
            if (preg_match('/Percentage Used:\s+(\d+)%/', $txt, $m)) $attr['wear_pct'] = (int)$m[1];
            // the attribute table has a "WHEN_FAILED" column header: only an actual verdict or a failing attribute counts
            $r['passed'] = $txt === '' ? null : !preg_match('/test result:\s*FAILED|FAILING_NOW/', $txt);
        } else {
            $r['passed'] = (bool)($j['smart_status']['passed'] ?? true);
            foreach ($j['ata_smart_attributes']['table'] ?? [] as $a) {
                $map = [5 => 'reallocated', 197 => 'pending', 198 => 'offline_uncorrectable', 199 => 'crc', 187 => 'reported_uncorrect'];
                if (isset($map[$a['id']])) $attr[$map[$a['id']]] = (int)($a['raw']['value'] ?? 0);
            }
            if ($n = $j['nvme_smart_health_information_log'] ?? null) {
                $attr += ['media_errors' => (int)$n['media_errors'], 'wear_pct' => (int)$n['percentage_used'],
                          'spare_pct' => (int)$n['available_spare'], 'critical_warning' => (int)$n['critical_warning']];
            }
            if (isset($j['temperature']['current'])) $r['temp_c'] = (int)$j['temperature']['current'];
        }
        $r['attributes'] = $attr;
        $out[] = $r;
    }
    return $out;
}

function log_groups(): array
{
    // every container's last 7 days, error-ish lines grouped by their shape (numbers, ids and IPs removed)
    $out = [];
    foreach (containers() as $name => $c) {
        if ($c['state'] !== 'running') continue;
        $raw = sh('docker logs --since 168h --tail 40000 ' . escapeshellarg($name));
        $groups = [];
        foreach (explode("\n", $raw) as $l) {
            if (!preg_match('/\b(error|exception|fatal|panic|critical|traceback)\b/i', $l)) continue;
            $low = strtolower($l);
            foreach (LOG_NOISE as $n) if (str_contains($low, $n)) continue 2;
            $clean = preg_replace('/\x1b?\[[0-9;]*m/', '', no_ips($l));
            $key = preg_replace(['/\d{4}-\d\d-\d\d[T ][\d:.,]+Z?/', '/[0-9a-f]{8,}/i', '/\d+/'], ['', '#', '#'], $clean);
            $key = mb_substr(trim($key), 0, 160);
            $groups[$key] = ['n' => ($groups[$key]['n'] ?? 0) + 1, 'example' => mb_substr(trim($clean), 0, 240), 'id' => substr(md5($key), 0, 10)];
        }
        if (!$groups) continue;
        uasort($groups, fn($a, $b) => $b['n'] <=> $a['n']);
        $out[$name] = ['total' => array_sum(array_column($groups, 'n')), 'top' => array_values(array_slice($groups, 0, 4))];
    }
    uasort($out, fn($a, $b) => $b['total'] <=> $a['total']);
    return $out;
}

function cert_report(): array
{
    $base = '/mnt/cache/appdata/npmplus/data';
    $used = [];
    foreach (glob("$base/nginx/proxy_host/*.conf") ?: [] as $f) {
        if (preg_match('#/data/tls/certbot/live/(npm-\d+)/#', (string)file_get_contents($f), $m)) {
            preg_match('/server_name\s+([^;]+);/', (string)file_get_contents($f), $s);
            $used[$m[1]][] = trim(str_replace('"', '', explode(' ', trim($s[1] ?? '?'))[0]));
        }
    }
    $out = [];
    foreach ($used as $cert => $hosts) {
        $pem = "$base/tls/certbot/live/$cert/fullchain.pem";
        $x = @openssl_x509_parse((string)@file_get_contents($pem));
        if (!$x) { $out[] = ['cert' => $cert, 'hosts' => array_unique($hosts), 'error' => 'unreadable']; continue; }
        $out[] = ['cert' => $cert, 'hosts' => array_values(array_unique($hosts)), 'days_left' => round(($x['validTo_time_t'] - time()) / 86400, 1)];
    }
    usort($out, fn($a, $b) => ($a['days_left'] ?? -99) <=> ($b['days_left'] ?? -99));
    return $out;
}

function deep_check(): never
{
    $out = ['ok' => true, 'smart' => smart_report()];
    // parity: last line of Unraid's history "date|seconds|speed|exit|errors|action|size"
    $hist = array_filter(@file('/boot/config/parity-checks.log', FILE_IGNORE_NEW_LINES) ?: []);
    if ($last = end($hist)) {
        [$when, $secs, , $exit, $errors, $action] = array_pad(explode('|', $last), 6, '');
        $dt = DateTime::createFromFormat('Y M j H:i:s', trim($when));  // Unraid writes "2026 Nov 21 22:05:33"
        $ts = $dt ? $dt->getTimestamp() : 0;
        $out['parity'] = ['last' => date('Y-m-d', $ts), 'days_ago' => days_since($ts), 'hours' => round((int)$secs / 3600, 1),
                          'errors' => (int)$errors, 'exit' => (int)$exit, 'action' => $action];
    }
    $bk = [];
    $ab = json_decode((string)@file_get_contents('/boot/config/plugins/appdata.backup/config.json'), true);
    if (!empty($ab['destination'])) $bk['Appdata Backup'] = days_since((int)newest_in($ab['destination'], 'ab_*'));
    if (is_dir('/mnt/cache/appdata/tickettaker/data/backups')) $bk['TicketTaker database'] = days_since((int)newest_in('/mnt/cache/appdata/tickettaker/data/backups', '*.gz'));
    if (is_dir('/mnt/cache/appdata/authentik-backups')) $bk['Authentik dumps (taken before upgrades)'] = days_since((int)newest_in('/mnt/cache/appdata/authentik-backups'));
    if (is_dir('/mnt/cache/appdata/backups/plex-beta-update')) $bk['Plex DB snapshots (taken before updates)'] = days_since((int)newest_in('/mnt/cache/appdata/backups/plex-beta-update'));
    $out['backups_days_ago'] = $bk;
    $out['logs'] = log_groups();
    // updates: Unraid's own last plugin check (/tmp/plugins) against what's installed; OS version for the record
    $pl = '/usr/local/emhttp/plugins/dynamix.plugin.manager/scripts/plugin';
    $upd = [];
    foreach (glob('/var/log/plugins/*.plg') ?: [] as $f) {
        $n = basename($f);
        if (!is_file("/tmp/plugins/$n")) continue;
        $a = trim(sh("$pl version " . escapeshellarg($f)));
        $b = trim(sh("$pl version " . escapeshellarg("/tmp/plugins/$n")));
        if ($a !== '' && $b !== '' && $a !== $b && strcmp($b, $a) > 0) $upd[] = "$n $a → $b";
    }
    preg_match('/version="([^"]+)"/', (string)@file_get_contents('/etc/unraid-version'), $v);
    $out['updates'] = ['unraid' => $v[1] ?? '', 'plugins_checked' => is_dir('/tmp/plugins') ? date('Y-m-d', (int)filemtime('/tmp/plugins')) : null,
                       'plugins' => $upd];
    $sum = '/mnt/cache/appdata/security-scan/state/last-summary.txt';
    if (is_file($sum)) {
        $t = (string)file_get_contents($sum);
        $out['security_scan'] = ['date' => date('Y-m-d', (int)filemtime($sum)), 'days_ago' => days_since((int)filemtime($sum)),
                                 'new_criticals' => preg_match('/new criticals:\s*(\d+)/', $t, $m) ? (int)$m[1] : null,
                                 'summary' => mb_substr(trim($t), 0, 600)];
    }
    $out['certificates'] = cert_report();
    if (isset(containers()['crowdsec'])) {
        $b = json_decode(sh('docker exec crowdsec cscli bouncers list -o json'), true) ?: [];
        $out['crowdsec'] = ['bouncers' => array_map(fn($x) => ['name' => $x['name'] ?? '', 'minutes_since_pull' =>
            isset($x['last_pull']) ? round((time() - strtotime($x['last_pull'])) / 60) : null], $b),
            'capi' => str_contains(sh('docker exec crowdsec cscli capi status'), 'enabled')];
    }
    $health = [];
    foreach (['sonarr' => '/api/v3/health', 'radarr' => '/api/v3/health', 'lidarr' => '/api/v1/health', 'prowlarr' => '/api/v1/health'] as $app => $path) {
        if (!is_file("/mnt/cache/appdata/$app/config.xml")) continue;
        $h = arr_api($app, $path);
        $health[$app] = $h === null ? [['type' => 'error', 'message' => "$app did not answer"]]
            : array_map(fn($x) => ['type' => $x['type'] ?? '', 'message' => mb_substr((string)($x['message'] ?? ''), 0, 200)], $h);
    }
    $out['arr_health'] = $health;
    $libs = plex_api('/library/sections');
    $out['plex_libraries'] = array_map(fn($s) => ['title' => $s['title'] ?? '', 'type' => $s['type'] ?? '',
        'days_since_scan' => isset($s['scannedAt']) ? days_since((int)$s['scannedAt']) : null, 'refreshing' => (bool)($s['refreshing'] ?? false)],
        $libs['MediaContainer']['Directory'] ?? []);
    out($out);
}

// ------------------------------------------------------------------ change log (GLaDOS)

define('CHANGELOG', (LOCAL && getenv('TT_OPS_CHANGELOG')) ? (string)getenv('TT_OPS_CHANGELOG') : '/mnt/cache/appdata/claude-tools/context/docs/README.md');

function changelog(string $b64): never
{
    // Built ONLY from validated fields: no free text from tickets or the model reaches this file, which Claude
    // sessions read as context.
    $p = b64json($b64);
    $f = fn(string $k, string $re, string $def = '') => (isset($p[$k]) && preg_match($re, (string)$p[$k])) ? (string)$p[$k] : $def;
    $server = $f('server', '/^(GLaDOS|Wheatley)$/');
    $action = $f('action', '/^(plex-restart|plex-update|site-apply|site-revert|container-restart)$/');
    if ($server === '' || $action === '') fail('Bad change-log fields.');
    $ok = ($p['outcome'] ?? '') === 'ok';
    $ref = $f('ref', '/^[A-Z]{2,4}\d{7}$/');
    $by = $f('by', "/^[A-Za-z0-9 .'-]{1,60}$/", 'an agent');
    $via = $f('via', '/^(ticket|rocky)$/', 'ticket');
    $container = $f('container', CONTAINER_RE);
    $site = $f('site', '/^[a-z0-9.-]{1,80}$/');
    $file = $f('file', '#^[A-Za-z0-9_./ -]{1,200}$#');
    $journal = $f('journal', '/^\d{8}-\d{6}-[0-9a-f]{6}$/');
    $secs = (int)($p['seconds'] ?? 0);
    $tag = $server === 'Wheatley' ? '[Wheatley] ' : '';
    $what = match ($action) {
        'plex-restart' => 'Plex server process restarted (s6, same version)',
        'plex-update' => 'Plex beta updater run on demand (plex-beta-update.sh)',
        'site-apply' => "Site text edited: $site " . ($file ? "`$file`" : 'a file'),
        'site-revert' => "Site edit undone: $site " . ($file ? "`$file`" : 'a file'),
        'container-restart' => "Container `$container` restarted",
    };
    $where = $via === 'rocky' ? 'from Ask Rocky' : ('from TicketTaker' . ($ref ? " $ref" : ''));
    $title = '### ' . date('Y-m-d H:i') . ": {$tag}{$what} by Rocky/TicketTaker, approved by $by" . ($ok ? '' : ' (FAILED)');
    $lines = ["- Automatic entry written by TicketTaker's ops helper ($where; fixed fields only, no free text)."];
    $lines[] = '- Result: ' . ($ok ? 'OK' : 'failed') . ($secs ? ", {$secs} s" : '') . '.' . ($journal ? " Undo id `$journal` (journal in `tickettaker-ops/journal/` on $server)." : '');
    $entry = $title . "\n" . implode("\n", $lines) . "\n\n";
    $h = fopen(CHANGELOG, 'r+');
    if (!$h || !flock($h, LOCK_EX)) fail('Change log not writable.');
    $doc = stream_get_contents($h);
    $pos = strpos($doc, "\n### ");
    $doc = $pos === false ? $doc . "\n" . $entry : substr($doc, 0, $pos + 1) . $entry . substr($doc, $pos + 1);
    ftruncate($h, 0);
    rewind($h);
    fwrite($h, $doc);
    fflush($h);
    flock($h, LOCK_UN);
    fclose($h);
    note("change log: $title");
    out(['ok' => true, 'title' => $title]);
}

function site_revert(string $id): never
{
    if (!preg_match('/^\d{8}-\d{6}-[0-9a-f]{6}$/', $id)) fail('Bad undo id.');
    $dir = JOURNAL_DIR . "/$id";
    $meta = json_decode((string)@file_get_contents("$dir/meta.json"), true);
    if (!$meta || isset($meta['reverted'])) fail($meta ? 'Already undone.' : 'Unknown undo id.');
    $s = site((string)$meta['site']);
    $path = editable($s['root'], (string)$meta['file']);
    if (!hash_equals((string)$meta['sha_after'], hash('sha256', (string)file_get_contents($path))))
        fail('The file was changed again after this edit; undo it by hand (journal ' . $id . ').');
    write_like($path, (string)file_get_contents("$dir/original"));
    $git = commit($s, (string)$meta['file'], "TicketTaker: undo $id");
    $meta['reverted'] = date('c');
    file_put_contents("$dir/meta.json", json_encode($meta, JSON_UNESCAPED_SLASHES));
    note("site edit $id undone");
    notify('Site edit undone', "{$meta['site']}: {$meta['file']} restored (undo $id).");
    out(['ok' => true, 'site' => $meta['site'], 'file' => $meta['file'], 'git' => $git]);
}

// ------------------------------------------------------------------ dispatch

$cmd = getenv('SSH_ORIGINAL_COMMAND');
if ($cmd === false) $cmd = implode(' ', array_slice($argv, 1));   // local testing as root
$parts = preg_split('/\s+/', trim((string)$cmd), -1, PREG_SPLIT_NO_EMPTY);
if (count($parts) > 3) fail('Too many arguments.');
foreach ($parts as $a) if (!preg_match('/^[A-Za-z0-9_=-]{1,40000}$/', $a)) fail('Bad argument.');
$verb = $parts[0] ?? '';
$a1 = $parts[1] ?? null;
$a2 = $parts[2] ?? null;
note('request: ' . $verb . ($a1 && strlen($a1) < 60 ? " $a1" : ''));

match ($verb) {
    'ping' => out(['ok' => true]),
    'plex-health' => plex_health(),
    'plex-restart' => plex_restart(ticket_ref($a1)),
    'plex-update' => plex_update(ticket_ref($a1)),
    'site-list' => out(['ok' => true, 'sites' => array_values(sites())]),
    'site-find' => ($a1 && $a2) ? site_find($a1, $a2) : fail('Usage: site-find SITE B64'),
    'site-preview' => ($a1 && $a2) ? site_preview($a1, $a2) : fail('Usage: site-preview SITE B64'),
    'site-apply' => ($a1 && $a2) ? site_apply($a1, $a2) : fail('Usage: site-apply SITE B64'),
    'site-revert' => $a1 ? site_revert($a1) : fail('Usage: site-revert ID'),
    'site-errors' => $a1 ? site_errors($a1) : fail('Usage: site-errors SITE'),
    'container-status' => container_status($a1),
    'container-restart' => $a1 ? container_restart($a1, ticket_ref($a2)) : fail('Usage: container-restart NAME [TICKET]'),
    'server-health' => server_health(),
    'downloads' => downloads(),
    'deep-check' => deep_check(),
    'changelog' => ($a1 && gethostname() !== 'Wheatley') ? changelog($a1) : fail('The change log lives on GLaDOS.'),
    default => fail('Unknown action.'),
};
