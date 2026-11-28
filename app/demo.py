"""Demo data for screenshots and local testing: `python -m app.demo` against an empty DEV_MODE database.
All people and addresses are fictional (example.com)."""

from datetime import date, timedelta

from sqlalchemy import select

from . import seed, tickets
from .db import SessionLocal
from .models import Activity, CatalogItem, Category, Group, KbArticle, Person, Project, Task, utcnow


def main() -> None:
    from .main import run_migrations

    run_migrations()
    with SessionLocal() as db:
        seed.run(db)
        if db.scalar(select(Person).where(Person.sub == "demo-morgan")):
            print("demo data already present")
            return
        morgan = Person(name="Morgan Reyes", email="morgan@example.com", sub="demo-morgan", is_agent=True,
                        is_admin=True)
        jordan = Person(name="Jordan Kim", email="jordan@example.com", sub="demo-jordan", is_agent=True)
        casey = Person(name="Casey Morgan", email="casey@example.com", sub="demo-casey")
        db.add_all([morgan, jordan, casey])
        db.flush()
        desk = db.scalar(select(Group).where(Group.name == "Service Desk"))
        sites = db.scalar(select(Group).where(Group.name == "Web Sites"))
        infra = db.scalar(select(Group).where(Group.name == "Infrastructure"))
        desk.members = [morgan, jordan]
        sites.members = [morgan]
        infra.members = [jordan, morgan]
        cat = {c.name: c for c in db.scalars(select(Category))}
        now = utcnow()

        def person(name, email):
            return tickets.person_for_email(db, email, name)

        rows = [
            ("incident", "Plex buffering on the living room TV", "Every show stops after a few minutes and "
             "spins. Started yesterday evening. Other devices seem fine.", person("Dana Lewis", "dana@example.com"),
             2, 2, cat["Media / streaming"], jordan, "in_progress", 26),
            ("incident", "Can't sign in to the photo site", "It says my passkey isn't recognized. I set it up on "
             "my old phone.", casey, 3, 1, cat["Sign-in / account"], None, "new", 3),
            ("incident", "Guest Wi-Fi is down", "Visitors can't connect to the guest network at all. The main "
             "network works.", person("Sam Patel", "sam@example.com"), 1, 1, cat["Network / Wi-Fi"], morgan,
             "in_progress", 1),
            ("incident", "Contact form on the wedding site returns an error", "After pressing Send it shows "
             "\"Something went wrong\". Tried twice on Safari.", person("Avery Chen", "avery@example.com"), 2, 2,
             cat["Website or online service"], None, "new", 5),
            ("incident", "Printer shows offline", "The office printer shows offline on both laptops.",
             person("Dana Lewis", "dana@example.com"), 3, 2, cat["Device"], jordan, "on_hold", 50),
        ]
        made = []
        for kind, title, desc, req, imp, urg, c, who, st, hours in rows:
            t = tickets.create(db, kind=kind, title=title, description=desc, requester=req, opened_by=req,
                               source="public" if not req.sub else "portal", impact=imp, urgency=urg, category=c,
                               notify=False)
            t.created_at = t.updated_at = now - timedelta(hours=hours)
            for s in t.slas:
                s.started_at = s.resumed_at = t.created_at
            db.flush()
            for a in db.scalars(select(Activity).where(Activity.ticket_id == t.id)):
                a.created_at = t.created_at
            changes = {}
            if who:
                changes["assignee_id"] = who.id
            if st != "new":
                changes["state"] = st
            if st == "on_hold":
                changes["hold_reason"] = "awaiting_requester"
            if changes:
                tickets.apply(db, t, who or morgan, changes, now=t.created_at + timedelta(minutes=40))
            made.append(t)
        tickets.add_comment(db, made[0], jordan, "Thanks Dana. Can you tell me which app you're using on the TV, "
                            "and whether it happens with every show?", internal=False,
                            now=made[0].created_at + timedelta(hours=2))
        tickets.add_comment(db, made[0], made[0].requester, "The Plex app on the Apple TV. Every show, even old "
                            "ones.", internal=False, now=made[0].created_at + timedelta(hours=5))
        tickets.add_comment(db, made[0], jordan, "Apple TV is direct playing; transcoder idle. Suspect Wi-Fi "
                            "on that TV: signal -78 dBm. Try the wired port.", internal=True,
                            now=made[0].created_at + timedelta(hours=6))
        tickets.add_comment(db, made[4], jordan, "Could you check whether the printer's screen shows a Wi-Fi "
                            "icon? A photo would help.", internal=False, now=made[4].created_at + timedelta(hours=1))

        item = db.scalar(select(CatalogItem).where(CatalogItem.slug == "website-change"))
        r = tickets.create(db, kind="request", title="Website change", description="Please add the new photos "
                           "to the gallery page.", requester=person("Avery Chen", "avery@example.com"), opened_by=None,
                           source="public", urgency=3, catalog_item=item, notify=False,
                           variables=[{"label": "Page address", "value": "https://example.com/gallery"},
                                      {"label": "What should change?", "value": "Add the 12 photos from the "
                                                                                "shared folder."}])
        r.created_at = now - timedelta(days=2)
        tickets.apply(db, r, morgan, {"assignee_id": morgan.id})
        done = tickets.create(db, kind="request", title="Account or access", description="Access to the shared "
                              "drive for the new laptop.", requester=casey, opened_by=casey, source="portal",
                              notify=False)
        tickets.apply(db, done, morgan, {"state": "resolved", "resolution_code": "fulfilled",
                                         "resolution_notes": "Added you to the Family group; sign out and back in."})

        p1 = Project(number=tickets.next_number(db, "PRJ"), name="Home network refresh", state="active",
                     owner_id=morgan.id, start_date=date.today() - timedelta(days=12),
                     due_date=date.today() + timedelta(days=20),
                     description="Replace the two old access points, move the guest network to its own VLAN, "
                                 "and run a cable to the living room TV.")
        p2 = Project(number=tickets.next_number(db, "PRJ"), name="Wedding website launch", state="active",
                     owner_id=morgan.id, due_date=date.today() + timedelta(days=45),
                     description="Finish the RSVP page, photos, and the editor for the couple.")
        p3 = Project(number=tickets.next_number(db, "PRJ"), name="Media library cleanup", state="planned",
                     owner_id=jordan.id)
        db.add_all([p1, p2, p3])
        db.flush()
        made[2].project_id = p1.id
        made[0].project_id = p1.id
        tasks_ = [
            (p1, "Order two access points", "done", morgan, -6, 2),
            (p1, "Create guest VLAN and SSID", "in_progress", morgan, 2, 2),
            (p1, "Run cable to the living room", "todo", jordan, 9, 3),
            (p1, "Update the network diagram", "todo", None, 18, 4),
            (p1, "Retire the old access points", "blocked", jordan, 14, 3),
            (p2, "RSVP form", "done", morgan, -3, 2),
            (p2, "Photo gallery", "in_progress", morgan, 5, 3),
            (p2, "Editor walkthrough with the couple", "todo", morgan, 12, 3),
            (None, "Renew the website domain", "todo", morgan, -1, 2),
            (None, "Test restore of the nightly backups", "todo", morgan, 6, 2),
        ]
        for i, (p, title, st, who, due_in, prio) in enumerate(tasks_):
            db.add(Task(number=tickets.next_number(db, "TASK"), project_id=p.id if p else None, title=title, state=st,
                        assignee_id=who.id if who else None, due_date=date.today() + timedelta(days=due_in),
                        priority=prio, sort=i, created_by_id=morgan.id,
                        completed_at=now if st == "done" else None))
        for title, summary, body, category in [
            ("Connect to the guest Wi-Fi", "Network name, password location, and what to do if it won't connect.",
             "1. Choose **Home-Guest** in your Wi-Fi list.\n2. The password is on the card by the router.\n\n"
             "If it still won't connect, forget the network and try again.", "Network"),
            ("Set up a passkey for sign-in", "Use your phone or computer to sign in without a password.",
             "Open **Settings → Security** after signing in and choose *Add passkey*.", "Accounts"),
            ("Fix buffering in Plex", "Quick checks when videos stop and spin.",
             "- Restart the app\n- Lower the quality to 1080p\n- Use a wired connection if you can", "Media"),
        ]:
            db.add(KbArticle(number=tickets.next_number(db, "KB"), title=title, summary=summary, body=body,
                             category=category, visibility="public", state="published", author_id=morgan.id,
                             published_at=now, views=12))
        db.commit()
        print("demo data loaded")


if __name__ == "__main__":
    main()
