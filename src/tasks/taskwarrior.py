"""Aufrufe des Programms `task` (Taskwarrior 3) – ohne Django, damit auch die Brücke sie nutzen kann."""

import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# Beim Start aus launchd oder dem Finder fehlt Homebrew oft im PATH
EXTRA_PATH = ("/opt/homebrew/bin", "/usr/local/bin")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
BASE_ARGS = ("rc.confirmation=off", "rc.verbose=nothing", "rc.gc=off", "rc.json.array=on")
SNOOZE_DAYS_MAX = 365


class TaskError(Exception):
    """`task` lief nicht oder lieferte nichts Brauchbares. Die Meldung ist für die Kachel gedacht."""


def find_command(command="task"):
    if os.sep in command:
        return command if os.access(command, os.X_OK) else None
    search = os.pathsep.join([os.environ.get("PATH", ""), *EXTRA_PATH])
    return shutil.which(command, path=search)


def _run(command, args, timeout, what):
    try:
        result = subprocess.run([command, *BASE_ARGS, *args], capture_output=True, text=True,
                                timeout=timeout, stdin=subprocess.DEVNULL, check=False)
    except subprocess.TimeoutExpired:
        raise TaskError(f"{what} antwortet nicht") from None
    except OSError as exc:
        raise TaskError(f"task nicht startbar ({exc.strerror})") from None
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise TaskError(f"{what} fehlgeschlagen: {detail[0] if detail else f'Exit {result.returncode}'}")
    return result.stdout


def export(command, filters=("status:pending",), timeout=10):
    """Rohes JSON von `task export` als Liste. Hooks aus: Lesen soll nichts auslösen."""
    out = _run(command, ["rc.hooks=off", *filters, "export"], timeout, "task export")
    try:
        data = json.loads(out or "[]")
    except json.JSONDecodeError:
        raise TaskError("task export liefert kein JSON") from None
    if not isinstance(data, list):
        raise TaskError("task export liefert keine Liste")
    return [entry for entry in data if isinstance(entry, dict)]


def parse_date(value):
    """Datum aus `task export` (20261127T230000Z) → datetime in UTC."""
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def snoozed_due(due, days, now):
    """Neue Fälligkeit: `days` Tage ab dem späteren von Fälligkeit und heute, Uhrzeit bleibt.

    `now` muss in der Ortszeit sein (bestimmt „heute“ und die Uhrzeit des Fälligkeitstages).
    """
    local_due = due.astimezone(now.tzinfo)
    base = max(local_due.date(), now.date())
    target = datetime.combine(base + timedelta(days=days), local_due.time())
    # Über die Sommerzeitgrenze hinweg die Ortszeit neu bestimmen, nicht den alten Versatz mitnehmen
    if isinstance(now.tzinfo, ZoneInfo):
        target = target.replace(tzinfo=now.tzinfo)
    else:  # fester Versatz, etwa aus datetime.now().astimezone(): Systemzeitzone des Macs
        target = target.astimezone()
    return target.astimezone(timezone.utc)


def _pending(command, uuid, timeout):
    """Der offene Task mit dieser UUID, sonst TaskError."""
    if not UUID_RE.fullmatch(uuid or ""):
        raise TaskError("ungültige Task-Kennung")
    task = next((t for t in export(command, (uuid,), timeout) if t.get("uuid") == uuid), None)
    if task is None or task.get("status") != "pending":
        raise TaskError("Task nicht gefunden oder nicht mehr offen")
    return task


def snooze(command, uuid, days, now, timeout=10):
    """Verschiebt einen offenen Task und gibt das neue Datum (UTC) zurück: das Wunschdatum, sonst die Deadline.

    Steht beides da, bleibt die Deadline fest; über sie hinaus geht es nicht."""
    if not UUID_RE.fullmatch(uuid or ""):
        raise TaskError("ungültige Task-Kennung")
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= SNOOZE_DAYS_MAX:
        raise TaskError(f"Snooze nur um 1–{SNOOZE_DAYS_MAX} Tage")
    task = _pending(command, uuid, timeout)
    due, wish = parse_date(task.get("due")), parse_date(task.get("scheduled"))
    if due is None and wish is None:
        raise TaskError("Task hat kein Fälligkeitsdatum")
    if not can_snooze(wish, due, days, now):
        raise TaskError("Wunschdatum läge nach der Deadline")
    new_date = snoozed_due(wish or due, days, now)
    field = "scheduled" if wish else "due"
    _run(command, [uuid, "modify", f"{field}:{new_date.strftime('%Y%m%dT%H%M%SZ')}"], timeout, "task modify")
    return new_date


def can_snooze(wish, due, days, now):
    """Lässt sich der Task um `days` Tage verschieben, ohne dass das Wunschdatum nach der Deadline läge?"""
    if wish and due:
        return snoozed_due(wish, days, now).astimezone(now.tzinfo).date() <= due.astimezone(now.tzinfo).date()
    return bool(wish or due)


def done(command, uuid, timeout=10):
    """Hakt einen offenen Task ab (`task <uuid> done`). Gibt seine Beschreibung zurück."""
    task = _pending(command, uuid, timeout)
    _run(command, [uuid, "done"], timeout, "task done")
    return task.get("description", "")


def delete(command, uuid, timeout=10):
    """Löscht einen offenen Task (`task <uuid> delete`). Gibt seine Beschreibung zurück.

    Von einem wiederkehrenden Task geht nur dieser eine Termin weg, die übrigen bleiben.
    """
    task = _pending(command, uuid, timeout)
    _run(command, ["rc.recurrence.confirmation=no", uuid, "delete"], timeout, "task delete")
    return task.get("description", "")


# --- Neuer Task ------------------------------------------------------------------------------------

DESCRIPTION_MAX = 300
PROJECT_MAX = 80
TAGS_MAX = 10
ANNOTATION_MAX = 500
PRIORITIES = ("", "H", "M", "L")
# Bewusst eng: Leerzeichen, Doppelpunkte oder Klammern würde `task` als eigene Argumente oder Filter lesen
PROJECT_RE = re.compile(r"\w[\w.\-]*")
TAG_RE = re.compile(r"\w[\w\-]*")
DATE_FIELDS = ("scheduled", "due")  # Wunschdatum und Deadline, so heißen sie in Taskwarrior
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_CREATED_RE = re.compile(r"Created task (\d+)")
_CREATED_UUID_RE = re.compile(rf"Created task ({UUID_RE.pattern})")


def new_task_errors(fields):
    """Fehler je Feld (leer = in Ordnung). `fields`: description, project, tags (Liste), priority,
    scheduled (Wunschdatum) und due (Deadline), beide JJJJ-MM-TT oder leer, annotation (neue Anmerkung). Prüft auch die Brücke, damit sie nur Taskwarrior-taugliche Werte weitergibt."""
    errors = {}
    description = fields.get("description")
    if not isinstance(description, str) or not description.strip():
        errors["description"] = "fehlt"
    elif len(description) > DESCRIPTION_MAX or "\n" in description or "\r" in description:
        errors["description"] = f"eine Zeile, höchstens {DESCRIPTION_MAX} Zeichen"
    note = fields.get("annotation") or ""
    if not isinstance(note, str) or len(note) > ANNOTATION_MAX or "\n" in note or "\r" in note:
        errors["annotation"] = f"eine Zeile, höchstens {ANNOTATION_MAX} Zeichen"
    project = fields.get("project") or ""
    if not isinstance(project, str) or (project and (len(project) > PROJECT_MAX or not PROJECT_RE.fullmatch(project))):
        errors["project"] = "ungültiges Zeichen"
    tags = fields.get("tags") or []
    if not isinstance(tags, list) or not all(isinstance(t, str) and TAG_RE.fullmatch(t) for t in tags):
        errors["tags"] = "ungültiges Zeichen"
    elif len(tags) > TAGS_MAX:
        errors["tags"] = f"höchstens {TAGS_MAX}"
    if (fields.get("priority") or "") not in PRIORITIES:
        errors["priority"] = "H, M, L oder keine"
    for key in DATE_FIELDS:
        value = fields.get(key) or ""
        if not isinstance(value, str) or (value and not _valid_date(value)):
            errors[key] = "kein Datum"
    wish, due = fields.get("scheduled"), fields.get("due")
    if wish and due and not errors.keys() & set(DATE_FIELDS) and wish > due:  # JJJJ-MM-TT: Text sortiert richtig
        errors["scheduled"] = "liegt nach der Deadline"
    return errors


def _valid_date(text):
    if not DATE_RE.fullmatch(text):
        return False
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def edit_fields(task, tzinfo):
    """Felder eines Tasks aus `task export` so, wie sie im Formular stehen (Daten als JJJJ-MM-TT in
    der Ortszeit `tzinfo`)."""
    dates = {key: parse_date(task.get(key)) for key in DATE_FIELDS}
    return {
        "description": task.get("description") or "",
        "project": task.get("project") or "",
        "tags": sorted(task.get("tags") or []),
        "priority": task.get("priority") or "",
        **{key: day.astimezone(tzinfo).strftime("%Y-%m-%d") if day else "" for key, day in dates.items()},
    }


def changed_fields(fields, current):
    """Nur die Felder, die sich gegenüber `current` (siehe `edit_fields`) ändern."""
    changed = {}
    for key, old in current.items():
        if key == "scheduled" and key not in fields:
            continue  # ein Aufrufer vor 0.7.0 kennt das Wunschdatum nicht und darf es nicht löschen
        new = fields.get(key)
        if new is None:
            new = [] if key == "tags" else ""
        if isinstance(new, list) and isinstance(old, list):
            same = set(map(str, new)) == set(old)
        else:
            same = new == old
        if not same:
            changed[key] = new
    return changed


def edit_errors(fields, current):
    """Wie `new_task_errors`, aber nur für geänderte Felder: Im Terminal geht mehr als hier (etwa Projekte
    mit Leerzeichen). Was schon so dasteht, darf bleiben."""
    changed = changed_fields(fields, current)
    if "due" in changed:
        changed.setdefault("scheduled", None)  # eine frühere Deadline kann vor dem alten Wunschdatum liegen
    changed["annotation"] = None  # kommt immer dazu, ersetzt nichts
    return {key: message for key, message in new_task_errors(fields).items() if key in changed}


def modify(command, uuid, fields, now, timeout=10):
    """Ändert einen offenen Task (`task <uuid> modify`), und zwar nur, was anders ist. `fields` wie bei `add`,
    ein leeres Feld löscht die Angabe. `annotation` kommt als weitere Anmerkung dazu. Gibt die Beschreibung zurück.

    Ein neuer Tag behält die Uhrzeit des alten Datums. `now` muss in der Ortszeit sein (wie bei `snooze`).
    """
    task = _pending(command, uuid, timeout)
    current = edit_fields(task, now.tzinfo)
    if errors := edit_errors(fields, current):
        key, message = next(iter(errors.items()))
        raise TaskError(f"ungültige Angabe ({key}: {message})")
    changed = changed_fields(fields, current)
    if changed:
        _modify(command, uuid, task, current, changed, now, timeout)
    _annotate(command, uuid, fields, timeout)
    return changed.get("description", current["description"]).strip()


def _modify(command, uuid, task, current, changed, now, timeout):
    args = []
    if "project" in changed:
        args.append(f"project:{changed['project']}")
    if "tags" in changed:
        args.extend(f"+{tag}" for tag in changed["tags"] if tag not in current["tags"])
        args.extend(f"-{tag}" for tag in current["tags"] if tag not in changed["tags"])
    if "priority" in changed:
        args.append(f"priority:{changed['priority']}")
    for key in DATE_FIELDS:
        if key in changed:
            args.append(f"{key}:{_moved_date(parse_date(task.get(key)), changed[key], now)}")
    if "description" in changed:
        args.extend(["--", changed["description"].strip()])
    _run(command, ["rc.recurrence.confirmation=no", uuid, "modify", *args], timeout, "task modify")


def _annotate(command, uuid, fields, timeout):
    if note := (fields.get("annotation") or "").strip():
        _run(command, [uuid, "annotate", "--", note], timeout, "task annotate")


def annotations(entry):
    """Anmerkungen eines Tasks aus `task export` als Liste {"entry": Zeitstempel, "description": Text}, älteste zuerst."""
    notes = [note for note in entry.get("annotations") or [] if isinstance(note, dict)]
    return sorted(({"entry": str(n.get("entry") or ""), "description": str(n.get("description") or "")} for n in notes),
                  key=lambda note: note["entry"])


def denotate(command, uuid, entry, timeout=10):
    """Löscht die Anmerkung mit dem Zeitstempel `entry` (wie im Export, je Task eindeutig). Gibt ihren Text zurück.

    `task denotate` sucht nach dem Text und nimmt zuerst eine Anmerkung, die ganz so lautet.
    """
    task = _pending(command, uuid, timeout)
    note = next((n for n in annotations(task) if n["entry"] == entry), None)
    if note is None:
        raise TaskError("Anmerkung nicht gefunden")
    _run(command, ["rc.recurrence.confirmation=no", uuid, "denotate", "--", note["description"]], timeout, "task denotate")
    return note["description"]


def _moved_date(old, day, now):
    """Wert für `due:` und `scheduled:` – der neue Tag mit der alten Uhrzeit; ohne altes Datum nur der Tag."""
    if not day or old is None:
        return day
    target = datetime.combine(datetime.strptime(day, "%Y-%m-%d").date(), old.astimezone(now.tzinfo).time())
    # Ortszeit am neuen Tag, siehe snoozed_due
    target = target.replace(tzinfo=now.tzinfo) if isinstance(now.tzinfo, ZoneInfo) else target.astimezone()
    return target.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def add(command, fields, timeout=10):
    """Legt einen Task an (`task add`). Gibt (ID oder None, Beschreibung) zurück.

    Die Beschreibung steht hinter `--`: Was darin wie `project:x`, `+tag` oder `due:…` aussieht, bleibt Text.
    Ein Datum ohne Uhrzeit setzt Taskwarrior auf Mitternacht in der Ortszeit des Macs.
    Mit einer Anmerkung (`annotation`) nennt Taskwarrior die UUID statt der ID, um sie dort anzuhängen.
    """
    errors = new_task_errors(fields)
    if errors:
        key, message = next(iter(errors.items()))
        raise TaskError(f"ungültige Angabe ({key}: {message})")
    description = fields["description"].strip()
    note = (fields.get("annotation") or "").strip()
    args = [f"rc.verbose={'new-uuid' if note else 'new-id'}", "add"]
    if fields.get("project"):
        args.append(f"project:{fields['project']}")
    args.extend(f"+{tag}" for tag in fields.get("tags") or [])
    if fields.get("priority"):
        args.append(f"priority:{fields['priority']}")
    args.extend(f"{key}:{fields[key]}" for key in DATE_FIELDS if fields.get(key))
    out = _run(command, [*args, "--", description], timeout, "task add")
    if note:
        if not (match := _CREATED_UUID_RE.search(out)):
            raise TaskError("Task angelegt, aber ohne die Anmerkung")
        _annotate(command, match.group(1), fields, timeout)
        return None, description
    match = _CREATED_RE.search(out)
    return (int(match.group(1)) if match else None), description
