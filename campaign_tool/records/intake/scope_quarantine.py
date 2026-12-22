#!/usr/bin/env python3
"""Quarantine only derived/private copies by exact source path. Never read originals.

Mail the ledger has already saved cannot be taken out yet. Naming its message or
an attachment refuses with exit 2 and changes nothing."""
import argparse, collections, contextlib, fcntl, json, os, pathlib, shutil, sqlite3, sys
if __package__:
    from . import folder as intake
else:
    import folder as intake

class Refused(ValueError):
    """Nothing was written; the message holds codes and positions, never a path."""


def refuse_saved_mail(out, paths):
    """Refuse named paths of mail that the ledger beside this intake already holds.

    Receipts keep paths relative to the export root, so a named path is compared by
    its trailing components: too wide a match can only refuse. A ledger or receipt
    that cannot be read refuses too, because then the answer is unknown. Mail rows
    of the old import name no receipt and so no path: they are counted, not compared.
    Like ``run_stages.snapshot_ro`` this creates no file beside the ledger: it reads
    a settled one as immutable and refuses while writes are unfinished.
    """
    ledger=out.parent/"ledger.sqlite"
    if not ledger.exists(): return
    def state():
        files=[pathlib.Path(str(ledger)+end) for end in ("","-wal","-journal")]
        return [(f.stat().st_ino,f.stat().st_size,f.stat().st_mtime_ns) if f.exists() else None for f in files]
    held=set(); old=0; before=state(); busy=before[2] or before[1] and before[1][1]
    def note(pairs):  # every object of a receipt: message, attachments, native items and streams
        held.update(pathlib.PurePath(v).parts for k,v in pairs if k in ("path","manifest_path") and isinstance(v,str))
    try:
        with contextlib.closing(sqlite3.connect(ledger.as_uri()+"?mode=ro&immutable=1",uri=True)) as db:
            for method,evidence in () if busy else db.execute("SELECT acquisition_method,evidence FROM occurrences WHERE kind='mail'"):
                if method!="verified_mail_export": old+=1; continue
                receipt=out/"verification-receipts"/json.loads(evidence)["receipt_sha256"]
                json.loads(receipt.read_bytes(),object_pairs_hook=note)
    except (OSError,ValueError,KeyError,TypeError,RecursionError,sqlite3.Error) as error:
        raise Refused("ledger_mail_unreadable (%s); nothing changed"%type(error).__name__) from None
    if busy or state()!=before:
        raise Refused("ledger_busy: the ledger has unfinished writes, a records run is writing or stopped midway; nothing changed. Run again after the next run has ended")
    named=[pathlib.PurePath(path).parts for path in paths]
    found=[n for n,parts in enumerate(named,1) if any(parts[i:] in held for i in range(len(parts)))]
    if found:
        raise Refused("path_held_by_ledger: %d of %d named paths belong to saved mail (argument %s); nothing changed. Run again without them to quarantine the rest"
                      %(len(found),len(paths),", ".join(map(str,found))))
    if old: print("note: %d older mail rows name no receipt; their paths were not compared"%old,file=sys.stderr)


def quarantine_hashes(named, edges, outside_uses=()):
    """Select downward scope without taking bytes still used by another parent.

    Only explicitly named hashes add their direct containers. Discovered children
    never add parents: a shared logo must not pull unrelated archives into scope.
    Prune outside-parent dependencies transitively, including initial seeds, so a
    retained nested container also protects all of its descendants. A discovered
    descendant in ``outside_uses`` is still needed by an unnamed in-scope top-level
    source file (an occurrence with no container, so no edge parent) and is pruned
    the same way. Named hashes and their direct containers are the operator's
    explicit target, so their own top-level occurrences do not protect them.
    """
    parents=collections.defaultdict(set); children=collections.defaultdict(set)
    for parent,child in edges:
        parents[child].add(parent); children[parent].add(child)
    hashes=set(named)
    for sha in named: hashes.update(parents[sha])
    seeds=set(hashes)
    todo=collections.deque(hashes)
    while todo:
        for child in children[todo.popleft()]:
            if child not in hashes:
                hashes.add(child); todo.append(child)
    outside_uses=set(outside_uses)-seeds
    todo=collections.deque(sha for sha in hashes if parents[sha]-hashes or sha in outside_uses)
    while todo:
        sha=todo.popleft()
        if sha in hashes:
            hashes.remove(sha)
            todo.extend(children[sha])
    return hashes


def quarantine(out, paths, config=None):
    config=config if config is not None else intake.load_config(output=str(out))
    config={**config,"output":str(pathlib.Path(out).absolute())}
    intake.validate_config(config,"report")
    os.umask(0o077); out=pathlib.Path(out).absolute()
    with (out/"writer.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        refuse_saved_mail(out,paths)
        db=sqlite3.connect(out/"intake.sqlite"); db.row_factory=sqlite3.Row; db.executescript(intake.SCHEMA)
        named=set(); matches={}; stamp=intake.now()
        for path in paths:
            if not pathlib.Path(path).is_absolute(): raise ValueError("exact absolute source paths required")
            found={r[0] for r in db.execute("SELECT sha FROM occurrences WHERE path=?",(path,))}
            named.update(found); matches[path]=found
        edges=[tuple(r) for r in db.execute("SELECT parent,child FROM edges")]
        # Top-level source files have no edge parent. Any such occurrence at a path
        # that is neither named now nor already scope-excluded still uses its bytes.
        excluded={r[0] for r in db.execute("SELECT path FROM scope_exclusions")}
        outside={r[1] for r in db.execute("SELECT path,sha FROM occurrences WHERE parent IS NULL")
                 if r[0] not in matches and r[0] not in excluded}
        hashes=quarantine_hashes(named,edges,outside)
        retained={}
        for path,found in matches.items():
            # A path can be excluded without globally excluding shared bytes.
            for sha in found & hashes:
                db.execute("INSERT OR IGNORE INTO scope_exclusions VALUES(?,?,?,?)",(path,sha,"unrelated_personal_record",stamp))
            if found-hashes:
                # Named bytes stay active because another in-scope use still needs them.
                retained[path]=sorted(found-hashes)
                db.execute("INSERT OR IGNORE INTO scope_exclusions VALUES(?,?,?,?)",(path,"","unrelated_personal_record_shared_bytes_retained",stamp))
                for sha in retained[path]:
                    intake.event(db,"scope-quarantine","scope","named_hash_retained_shared",path,sha,detail="named path excluded; bytes still used by an unnamed in-scope source or container, so not moved")
            elif not found:
                db.execute("INSERT OR IGNORE INTO scope_exclusions VALUES(?,?,?,?)",(path,"","unrelated_personal_record",stamp))
        qdir=out/"quarantine"; qdir.mkdir(exist_ok=True); os.chmod(qdir,0o700)
        q=sqlite3.connect(qdir/"restricted.sqlite"); q.executescript(intake.SCHEMA)
        units=0; derived=0; blobs=0
        for sha in sorted(hashes):
            for table,where in (("docs","sha=?"),("units","sha=?"),("occurrences","sha=?"),("edges","parent=? OR child=?")):
                args=(sha,sha) if table=="edges" else (sha,)
                for row in db.execute("SELECT * FROM "+table+" WHERE "+where,args):
                    q.execute("INSERT OR IGNORE INTO "+table+" VALUES("+",".join("?" for _ in row)+")",tuple(row))
                    if table=="units": units+=1
            q.commit()
            for row in db.execute("SELECT path FROM occurrences WHERE sha=?",(sha,)):
                db.execute("INSERT OR IGNORE INTO scope_exclusions VALUES(?,?,?,?)",(row[0],sha,"unrelated_personal_record_or_container",stamp))
            dest=qdir/sha; dest.mkdir(exist_ok=True)
            for source,name in ((out/"derived"/sha,"derived"),(out/"blobs"/sha,"blob")):
                if source.exists():
                    if (dest/name).exists(): raise ValueError("quarantine destination already exists; manual reconciliation needed")
                    shutil.move(str(source),str(dest/name))
                    if name=="derived": derived+=1
                    else: blobs+=1
            db.execute("DELETE FROM units WHERE sha=?",(sha,)); db.execute("DELETE FROM preservations WHERE sha=?",(sha,))
            db.execute("DELETE FROM edges WHERE parent=? OR child=?",(sha,sha))
            db.execute("UPDATE docs SET stage='out_of_scope',digest=NULL WHERE sha=?",(sha,))
            intake.event(db,"scope-quarantine","scope","quarantined_personal_hash",sha=sha,detail="originals untouched; content removed from active derived store")
        db.commit(); q.close()
        intake.atomic(out/"scope-excluded-hashes.json",sorted({r[0] for r in db.execute("SELECT sha FROM scope_exclusions WHERE sha!=''")}))
        intake.report(db,out,config)
        retained_hashes=sorted({sha for shas in retained.values() for sha in shas})
        result=dict(at=stamp,excluded_paths=len(paths),quarantined_hashes=len(hashes),prior_extracted_units=units,moved_derived_directories=derived,moved_blobs=blobs,originals_modified=0,
                    unmatched_paths=sum(not found for found in matches.values()),retained_named_paths=len(retained),retained_named_hashes=len(retained_hashes),
                    retained_named=[dict(path=path,sha256=shas) for path,shas in sorted(retained.items())])
        intake.atomic(out/"scope-event.json",result); print(intake.js(result)); db.close()
        if retained:
            print("warning: %d named path(s) excluded by path only; their bytes are still used by an unnamed in-scope source or container and remain in the active store (see retained_named)"%len(retained),file=sys.stderr)

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__); p.add_argument("--output"); p.add_argument("--config"); p.add_argument("paths",nargs="+"); a=p.parse_args()
    try:
        config=intake.load_config(a.config,output=a.output)
        intake.validate_config(config,"report")
    except (OSError,ValueError,TypeError) as error: p.error(str(error))
    try: quarantine(config["output"],a.paths,config)
    except Refused as refusal: p.exit(2,"refused: %s\n"%refusal)
