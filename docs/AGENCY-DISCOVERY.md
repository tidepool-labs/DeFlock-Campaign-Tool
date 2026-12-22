# The county list of agencies

`data/agencies/us-ca.json` names the public bodies of every California county that a records request may go to.
Every entry is an unverified suggestion; none claims that an agency uses ALPR.

## Seed format

Seeds live at `data/agencies/<country>-<state>.json` and follow
`schemas/agency-seed.schema.json` (see [CONTRACTS.md](CONTRACTS.md)). The
California seed is generated, not hand-edited:

```sh
python3 tools/build_agency_seed.py          # rewrite data/agencies/us-ca.json
python3 tools/build_agency_seed.py --check  # CI-style staleness check
```

Contributors edit the tables in `tools/build_agency_seed.py`. Each county row
holds the FIPS code, name, seat and a list of `(city, policing)` pairs where
policing is `"pd"` (own police department, gets a `police` entry),
`"sheriff"` (contracts with the county sheriff, gets only a `city_council`
entry whose source note says so), `("contract", "<agency>")` (contracts with
another agency) or `None` (unknown; council only, source note says verify).
Every county gets a sheriff, board of supervisors, district attorney and one
CHP entry (`jurisdiction_name: "California Highway Patrol"`, so each county's list
includes the statewide agency; requests go to CHP headquarters public records).

UC and CSU campus police departments (33, from the `CAMPUSES` table) are
seeded per county as kind `campus_police`, after the CHP entry. Each entry is unverified with null
contacts; its source note says to submit to the campus records office, which
is separate from the city and county records offices and has its own
procedure. Private universities are not seeded.

California community college district police departments (36, from the
`CCD_POLICE` table) are seeded in the county of the district office as kind
`ccd_police`, after the campus police entries. Only districts that operate
their own police department are listed; a district that contracts a city
police department or the county sheriff, or that staffs unsworn campus
safety officers, is not, and 36 of the 72 districts in the Chancellor's
Office directory are absent for that reason or because no official page
confirmed a department.
Each entry is unverified with null contacts; its source note says the entry
was seeded from the district's official page and to submit to the district
records office, which is separate from the city, county and campus records
offices. The page each row came from is recorded in the pull request that
added it, not in the seed.

California K-12 school district police departments (19, from the
`SCHOOL_POLICE` table) are seeded in the county of the district office as kind
`school_police`, after the community college district entries. Only districts
that operate their own police department (Education Code 38000) are listed. A
district served by school resource officers from a city police department or
the county sheriff is not listed: those officers' records are the city's or
the sheriff's, so request them from that agency. A district with only a
security or safety division, or whose department could not be confirmed from
an official page, is also absent. Each entry is unverified with null contacts; its source note says
the entry was seeded from the district's official page and to submit to the
district records office, which is separate from the city, county, campus and
community college records offices. The page each row came from is recorded in
the pull request that added it, not in the seed.

California special-district police departments (9 entries for 4 districts
and joint powers authorities, from the `DISTRICT_POLICE` table) are seeded as
kind `district_police`, after the school district entries: transit (BART),
port and harbor (San Diego Unified Port District) and park district (East
Bay Regional Park District, Fulton-El Camino Recreation and Park District)
police. A district serving several counties has one entry per county it
serves, with the county slug in its id (for example
`ca-san-francisco-bay-area-rapid-transit-district-police-alameda`), so each
county's list has it; the entry's source note names its type and that county.
Only a district that employs its own sworn police department, and whose
official pages name each county it serves, is listed: the Burbank-Glendale-
Pasadena Airport Authority and Stockton Port District police pages do not name
a county, so those two are absent until an official page does. A
district that contracts with a sheriff or a city police department (SacRT,
VTA, the Oxnard Harbor District) is not listed: those officers' records are
the contracted agency's, so request them from that agency. A port, harbor or
airport police department that is a department of a city (Los Angeles, Long
Beach, Oakland, San Francisco, San Jose) is not a district and is absent too. Each entry is unverified
with null contacts; its source note says the entry was seeded from the
district's official page and to submit to the district records office, which
is separate from the city, county, campus, community college and school
records offices. The page each row came from is recorded in the pull request
that added it, not in the seed.

### California fusion centers

Fusion-center suggestions are unverified; a listing is not evidence of ALPR use or data sharing.

California regional intelligence (fusion) centers are seeded as kind `fusion_center` from the `FUSION_CENTERS`
table in `tools/build_agency_seed.py`, after the special-district entries and before the city entries. A center is
listed only when official pages state both of two facts: the counties it serves (one official page) and its host or
governing agency (one official page, which may be a different page). Official means the center's own site, its host
agency's own site, or a state or federal government page (G decision 2026-11-04). Each fact is cited by the page that
states it; a county list or host is never inferred from a news story, directory, map or similar center. A statewide
center (the State Threat Assessment Center, STAC) has no enumerated counties and is not listed. The validator checks
transcription structure only (https pages, a real non-future `checked_on` date, known county codes, no duplicates),
never that a page says what the row claims, so review the pages below before relying on a row.

Each center gets one entry per county it explicitly serves, id `ca-<center>-fusion-center-<county>`; none is copied
to a neighboring county or placed by headquarters. Every entry is unverified with null contacts, and its two
`sources` entries each carry the https page, `accessed` and `checked_on` for one fact (the county, the host). The
source title tells you to verify the records custodian: the host's records office may not be the center's.

| Center (as the page names it) | Host or governing agency (host page) | County served (county page) | checked_on |
| --- | --- | --- | --- |
| Orange County Intelligence Assessment Center | Orange County Sheriff's Department ([Counter-Terrorism Bureau page](https://www.ocsheriff.gov/commands-divisions/investigations-special-operations-command/operations-support-intelligence-0)) | Orange ([DHS page](https://www.dhs.gov/see-something-say-something/reporting/california/ociac)) | 2026-11-04 |

1 center, 1 county entry. Left out, with the exact missing fact (pages read 2026-11-04):

| Center | Page(s) checked | Missing fact |
| --- | --- | --- |
| Joint Regional Intelligence Center (JRIC) | jric.org home (names Los Angeles, Riverside, San Bernardino, San Luis Obispo, Santa Barbara and Ventura); the FBI 2006 story and the LA Sheriff's manual name partners only | no official page states a host or governing agency; the center's page says only that it is a partnership of agencies |
| San Diego Law Enforcement Coordination Center (SD-LECC) | sd-lecc.org home (names San Diego and Imperial); the San Diego Sheriff's Special Investigations Division page | the county page calls it a collaborative partnership and the Sheriff page lists it among a division's units without saying the Sheriff hosts or governs it; no page states a host |
| California Central Intelligence Center / Sacramento Regional Threat Assessment Center (CCIC/SacRTAC) | sacrtac.org, ccic.ca.gov, DHS | no official page enumerates its counties (the "34 counties of the Eastern District" are not listed) and none states the host |
| Northern California Regional Intelligence Center (NCRIC) | ncric.ca.gov | the "15 county region" is not enumerated on the current pages and an older page lists 13 counties; the governing body is not an agency host |
| State Threat Assessment Center (STAC) | caloes.ca.gov | statewide: it serves no enumerated counties |

The other California centers were not checked and are not listed; add one only with its two official pages.

Coverage: all 58 counties, and all 482 incorporated cities, each with a
`city_council` entry and a policing value (own police department, county
sheriff, another agency, or not recorded). A city whose policing arrangement
is not recorded has a council entry only, and its source note says to verify.
`records_url`, `records_email`, `portal.url`, `place_fips`,
`flock_transparency_slug` and `muckrock_agency_id` are null until someone
verifies them, and `verified` is false everywhere. A wrong policing value is
a bug: open a PR against the table with the official page as the source.
Still unseeded: private security, tribal police, harbor patrols run by a
sheriff or a city, any special district whose police are contracted, and any
transit, port, airport or park district department no official page has
confirmed yet.

`flock_transparency_slug` is the last path part of the agency's own Flock
transparency page (`https://transparency.flocksafety.com/<slug>`), checked by
the organizer: lowercase letters, digits and single hyphens, at most 80
characters, or loading `content/agencies.json` stops naming the field. Nothing in this repository fetches it.

### Filling `place_fips` (network, organizer-run)

`python3 tools/refresh_agency_seed_online.py` downloads the Census Gazetteer
place file, keeps California incorporated places, writes
`data/agencies/us-ca.place-fips.json`, and rebuilds the seed. The build script
merges that overlay whenever it exists, so the JSON stays a deterministic
function of the tables plus the overlay. Tests and CI never run it; commit the
overlay and the rebuilt seed together.

## Automated evidence pass (`tools/agency_verify.py`)

The seed above is unverified: it lists agencies, not ALPR users. `agency_verify` is the
evidence pass that turns an unverified seed row into a **cited** verdict per agency. It reads
public web pages the seed already names - it opens no gate and closes none.

```sh
python3 tools/agency_verify.py run --seed data/agencies/us-ca.json --out NEWDIR [--agency SLUG ...] [--limit N]
python3 tools/agency_verify.py report NEWDIR
```

`run` fetches each agency's recorded index-page link (`records_url`) once and writes one
`agency-evidence-v1` row per agency into a new `NEWDIR` (0700, the row file 0600). A verdict is
a **field** decided from the citations alone, never from an agency's name, its county, or a
neighbour's verdict: `evidenced` (a citation naming an ALPR system or vendor on a page under the
agency's independently recorded optional `official_domain`), `likely` (a citation on a
third-party/regional page or with ownership unknown), `no-evidence`
(every recorded link fetched, nothing found), `unreachable` (a recorded link could not be
fetched, the reason named), `not-checked` (no link recorded yet). `evidenced` with zero
citations is structurally impossible. A citation stores the URL, fetch time, HTTP status, the
SHA-256 of the fetched bytes, the quote, and the quote's byte offset - so the claim is
checkable later and a page change shows as a changed hash, not a silent drift. The quote is
rejected if its context matches shared email/phone/plate or conservative address/officer-name
patterns; later clean windows are still considered. These heuristics do not replace privacy review.

**Limits.** Fetching is https-only, one request per recorded link, no crawling, no off-host
redirects, cached plain-text robots policies (missing permits, unreadable refuses), a fixed
polite delay, a per-run cap (`--limit`, default 25), a byte cap, a fixed
timeout, and a plain identifying user agent. Nothing is logged in, submitted, or sent; no form,
no search query, no robots-disallowed path. Fetched bytes are not stored - only the hash, the
status, and the quote. Nothing is written into the seed: promoting an `evidenced` row is a
separate, attended decision. The verdict is evidence about a public body, not an allegation.

## What organizers must verify before sending

The list is a starting point, not a mailing list. Before any request leaves:

1. **Custodian address.** Find the public-records email, form or mailing
   address on the agency's own official website (not a directory or a
   search-engine snippet) and record it in `agencies.json`
   (`records_email`, `records_url`). Confirm the agency actually polices the
   area: contract cities receive service from the sheriff or a neighbor.
2. **Portal.** Many agencies require a portal (NextRequest, GovQA, JustFOIA).
   Record `portal.vendor` and `portal.url`; a portal submission is still a
   request and needs the same approval and receipt. The engine does not read
   these fields; you enter the recipient yourself.
3. **Fee policy.** Read the agency's fee schedule, set an explicit cap in the
   draft, and keep the approval on file.
4. **Scope and dates.** Fill the date range and requester block; narrow the
   audit-log window if the agency's policy suggests a large volume.
5. **Law package status.** `draft` means no reviewed legal basis is attached
   ([records primer](RECORDS-PRIMER.md)); deadlines are reminders, not due dates.
6. **Approval.** Sending, fee payment and publication happen only after an
   organizer approval outside this tool, with the send receipt recorded.
