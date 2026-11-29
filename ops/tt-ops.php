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
const PROBE = '#(wp-|wordpress|xmlrpc|\.env|\.git|phpmyadmin|cgi-bin|/\.well-known/(?!acme)|\.aws|/vendor/|/actuator|/boaform|\.sql|\.bak|/admin\.php|/config\.|\.ya?ml$|serviceaccount|service-account|appsettings|credentials|secrets?\.|auth\.json|\.key$|id_rsa|\.pem$|/setup/|/install|\.DS_Store|/server-status|/console|/telescope|/debug)#i';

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
    foreach (tail_lines("$logs/access.log", 12_000_000) as $l) {
        if (!preg_match('#^\[([^\]]+)\] (\S+) \S+ \S+ "([A-Z]+) (\S+)[^"]*" (\d{3})#', $l, $m)) continue;
        if (!in_array(strtolower($m[2]), $domains, true)) continue;
        $ts = strtotime(str_replace('/', ' ', preg_replace('#^(\d+)/(\w+)/(\d+):#', '$1 $2 $3 ', $m[1])));
        if ($ts !== false && $ts < $since) continue;
        $code = (int)$m[5];
        $status[intdiv($code, 100) . 'xx'] = ($status[intdiv($code, 100) . 'xx'] ?? 0) + 1;
        $path = mb_substr(strtok($m[4], '?'), 0, 160);
        // bot scanners (WordPress, .env, .git, …) and deliberate blocks are noise, not site problems
        if ($code === 403 || $code === 444 || preg_match(PROBE, $path)) { $probes++; continue; }
        if ($code >= 400 && $code < 500) $paths4["$code $path"] = ($paths4["$code $path"] ?? 0) + 1;
        if ($code >= 500) $last5[] = "{$m[1]} {$m[3]} $path → $code";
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
         'blocked_probes' => $probes, 'top_4xx' => $top4, 'recent_5xx' => array_slice($last5, -8),
         'error_log' => array_slice($errs, -8), 'findings' => $findings]);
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
    default => fail('Unknown action.'),
};
