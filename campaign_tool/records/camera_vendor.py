"""Check the plate-reader vendor a letter names against the records we hold for that office."""
import re

from . import ask_ledger as ledger

LINE = re.compile(r"^- \[VENDOR\] `([a-z0-9-]+)` (.*)$", re.M)
# Same vocabulary as the retention table (agency_retention.ENUMS["vendor"]).
NAMES = {"flock": r"flock(?:\s+safety)?",
         "motorola-vigilant": r"motorola(?:\s+solutions)?|vigilant(?:\s+solutions)?|(?-i:LEARN)", "axon": r"axon"}
KNOWN = {key: re.compile(rf"\b(?:{words})\b", re.I) for key, words in NAMES.items()}
# Other systems seen in public sources. A letter may name one only after an `other` line records it for the office.
UNLISTED = re.compile(r"\b(?:verkada|genetec(?:\s+autovu)?|autovu|neology|elsag|rekor|omniq|epic\s+io"
                      r"|thomson\s+reuters|(?-i:PIPS|CLEAR\s+LPR))\b", re.I)
# A letter that describes the cameras or their data has to identify the right system.
SYSTEM = re.compile(r"\b(?:alprs?|lprs?|license[- ]plates?|plate[- ]read(?:ers?|ing)|plate[- ]recognition|cameras?)\b",
                    re.I)
NO_RECORDS = ["NO RECORDS"]


def _entry(fields):
    vendor, name, evidence = (f.strip() for f in fields.split(" | "))
    evidence = [cite.strip() for cite in evidence.split(" + ")]
    ledger.require(all(evidence) and len(set(evidence)) == len(evidence))
    others = [rx for other, rx in KNOWN.items() if other != vendor]
    if vendor == "unknown":
        ledger.require(name == "-" and evidence == NO_RECORDS)
    else:
        # The letter wording must identify this vendor and no other one.
        ledger.require((vendor == "other" or (vendor in KNOWN and KNOWN[vendor].search(name)))
                       and re.search(r"\w", name) and not any(rx.search(name) for rx in others)
                       and evidence != NO_RECORDS)
    return {"vendor": vendor, "name": name, "evidence": evidence}


def index(text):
    """One line per vendor the office used, such as an earlier and a current system.

    A malformed or repeated line, or `unknown` beside a vendor, leaves the office without a vendor.
    """
    found, invalid = {}, set()
    for key, fields in LINE.findall(text):
        try:
            entry = _entry(fields)
            entries = found.setdefault(key, [])
            ledger.require(all(e["name"].casefold() != entry["name"].casefold() for e in entries)
                           and (entry["vendor"] == "other" or all(e["vendor"] != entry["vendor"] for e in entries)))
            entries.append(entry)
            ledger.require(len(entries) == 1 or all(e["vendor"] != "unknown" for e in entries))
        except ValueError:
            invalid.add(key)
    return {key: entries for key, entries in found.items() if key not in invalid}


def _pattern(entry):
    if entry["vendor"] == "other":
        return re.compile(r"(?<!\w)%s(?!\w)" % re.escape(entry["name"]), re.I)
    return KNOWN[entry["vendor"]]


def misnamed(page, key, body):
    """Vendors the letter names that our records do not show for the office, including an office with none.

    A name recorded only for another office, or an unlisted system, counts too, unless that mention is part of this
    office's own name.
    """
    vendors = page.get("vendors", {})
    own = vendors.get(key, ())
    recorded = {e["vendor"] for e in own}
    wrong = {m.group(0) for vendor, rx in KNOWN.items() if vendor not in recorded and (m := rx.search(body))}
    mine = [m.span() for e in own if e["vendor"] != "unknown" for m in _pattern(e).finditer(body)]
    others = [_pattern(e) for office, entries in vendors.items() if office != key for e in entries
              if e["vendor"] == "other"]
    for rx in (*others, UNLISTED):
        wrong.update(m.group(0) for m in rx.finditer(body) if not any(s < m.end() and m.start() < t for s, t in mine))
    return sorted(wrong)


def shown(entries):
    return "no vendor" if entries[0]["vendor"] == "unknown" else " or ".join(e["name"] for e in entries)


def problems(data, key, body):
    """Letter-level findings. The source check needs the private held lists, absent from exports."""
    page, agency = data["strategy"], data["agencies"][key]
    entries = page.get("vendors", {}).get(key)
    wrong = misnamed(page, key, body)
    if not entries:
        if wrong or SYSTEM.search(body):
            return ["Record this office’s plate-reader vendor and its source before the letter describes the system."]
        return []
    out = []
    if "held" in agency:
        # Another custodian's record can show this office's vendor, such as a payment or permit.
        records = {r["cite"] for office in data["agencies"].values() for r in office.get("held", ())}
        records.update(m["cite"] for m in agency["messages"] if m["type"] == "received")
        if any(e["evidence"] != NO_RECORDS and not set(e["evidence"]) <= records for e in entries):
            out.append("Cite records we hold for this office’s plate-reader vendor.")
    if wrong:
        out.append("The letter names %s, but our records show %s for this office." % (", ".join(wrong), shown(entries)))
    elif (entries[0]["vendor"] != "unknown" and SYSTEM.search(body)
          and not any(_pattern(e).search(body) for e in entries)):
        out.append("Name this office’s plate-reader vendor from our records: %s." % shown(entries))
    return out
