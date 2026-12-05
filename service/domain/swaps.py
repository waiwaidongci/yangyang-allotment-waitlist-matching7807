"""Pre-arranged plot exchanges between housed households and atomic settlement.

A housed household records the plots it would accept in a swap. The consent
keeps its force while the household still holds the same original credential,
the destination plot is still held by the same household with the same
credential, and neither the application conditions nor the destination
conditions have changed. When a swap group is reformed, those earlier consents
still count.

Settlement picks vertex-disjoint rings of two or three households from the
valid consents, covering as many households as possible, and moves every ring
in one transaction. Households outside a ring stay on their original plot.
Settlement is keyed by an identifier, so a retry returns the stored result
instead of transferring again, and both the result and the new credentials can
be read back.
"""
from hashlib import sha256
import json

from . import applications, plots, policies
from .plots import bounded, label

DDL = (
    """CREATE TABLE IF NOT EXISTS swap_consent(
        applicant TEXT NOT NULL REFERENCES application(id),
        origin_plot TEXT NOT NULL REFERENCES plot(id),
        origin_offer TEXT NOT NULL,
        origin_generation INTEGER NOT NULL,
        origin_terms TEXT NOT NULL,
        application_revision INTEGER NOT NULL,
        application_terms TEXT NOT NULL,
        target_plot TEXT NOT NULL REFERENCES plot(id),
        target_generation INTEGER NOT NULL,
        target_holder TEXT NOT NULL REFERENCES application(id),
        target_offer TEXT NOT NULL,
        target_terms TEXT NOT NULL,
        consented_at INTEGER NOT NULL,
        PRIMARY KEY(applicant,target_plot)
    )""",
    """CREATE TABLE IF NOT EXISTS swap_settlement(
        settlement_id TEXT PRIMARY KEY,
        garden TEXT NOT NULL,
        at INTEGER NOT NULL,
        households INTEGER NOT NULL,
        cycles INTEGER NOT NULL,
        response TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS swap_transfer(
        settlement_id TEXT NOT NULL REFERENCES swap_settlement(settlement_id),
        applicant TEXT NOT NULL REFERENCES application(id),
        plot TEXT NOT NULL REFERENCES plot(id),
        prior_plot TEXT NOT NULL REFERENCES plot(id),
        prior_offer TEXT NOT NULL,
        credential TEXT NOT NULL UNIQUE,
        accepted_at INTEGER NOT NULL,
        cycle INTEGER NOT NULL,
        position INTEGER NOT NULL,
        PRIMARY KEY(settlement_id,applicant),
        UNIQUE(settlement_id,plot)
    )""",
)

MAX_TARGETS = 15
SETTLEMENT_KEYS = ("settlement", "settlement_id", "settlement-id", "swap", "batch", "id")
TARGET_KEYS = ("targets", "target_plots", "target-plots", "plots", "destinations",
               "places", "choices", "options", "locations", "preferences")
SINGULAR_TARGET_KEYS = ("target", "plot", "destination", "target_plot", "target-plot",
                        "plot_id", "plot-id")
CLOCK_KEYS = ("now", "at")
ORIGIN_KEYS = ("invitation", "credential", "offer", "origin_credential",
               "allocation", "allocation_credential", "reference")
COMPONENT_LIMIT = 12
DECOMPOSE_LIMIT = 24


class _BudgetExceeded(Exception):
    """Signals that the exact component search should fall back to greedy."""


def _pack_totals(pack):
    total = sum(len(ring) for ring in pack)
    return total, _solution_key(total, pack)


def credential(settlement, applicant, plot):
    """Return the fresh holding credential issued to a household after a swap."""
    digest = sha256(f"{settlement}\x1f{applicant}\x1f{plot}".encode()).hexdigest()[:24]
    return f"swap-{digest}"


def settlement_identifier(data):
    for key in SETTLEMENT_KEYS:
        if key in data:
            return label(data[key])
    return None


def clock(data):
    for key in CLOCK_KEYS:
        if key in data:
            return bounded(data[key], 0, 10**9)
    raise ValueError("A business time is required")


def holding(db, applicant):
    return db.execute("SELECT plot,offer,accepted_at FROM occupier WHERE applicant=?",
                      (applicant,)).fetchone()


def holding_for_plot(db, plot):
    return db.execute("SELECT applicant,offer,accepted_at FROM occupier WHERE plot=?",
                      (plot,)).fetchone()


def application_terms(person):
    return {"garden": person.garden, "area": person.area,
            "accessible": person.accessible, "raised": person.raised,
            "zones": list(person.zones)}


def plot_terms(plot):
    return {"garden": plot.garden, "zone": plot.zone, "area": plot.area,
            "raised": plot.raised, "accessible": plot.accessible, "open": plot.open}


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _person(db, data):
    """Resolve a housed household by application id, or by household and garden."""
    identifier = data.get("application", data.get("applicant"))
    if identifier is not None:
        return applications.get(db, identifier)
    garden, household = data.get("garden"), data.get("household")
    if garden is None or household is None:
        return None
    row = db.execute(
        """SELECT * FROM application WHERE garden=? AND household=?
           AND state='housed'""", (label(garden), label(household)),
    ).fetchone()
    return applications.from_row(row) if row else None


def _targets(data):
    """Return the destination plot identifiers and how prior consents are handled.

    Calls add to the household's existing set of destinations by default.
    ``replace`` (or ``keep: false``) clears earlier destinations first.
    """
    raw = None
    for key in TARGET_KEYS:
        if key in data:
            raw = data[key]
            break
    if raw is None:
        for key in SINGULAR_TARGET_KEYS:
            if key in data and isinstance(data[key], str):
                raw = [data[key]]
                break
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ValueError("Targets must be a list of plot identifiers")
    if len(raw) > MAX_TARGETS:
        raise ValueError(f"Select at most {MAX_TARGETS} target plots")
    labels = [label(value) for value in raw]
    if len(set(labels)) != len(labels):
        raise ValueError("A target plot cannot be listed twice")
    replacing = False
    if "replace" in data:
        replacing = plots.flag(data["replace"])
    if "keep" in data:
        replacing = not plots.flag(data["keep"])
    elif "append" in data:
        replacing = not plots.flag(data["append"])
    return labels, replacing


def _origin_reference(data):
    for key in ORIGIN_KEYS:
        if key in data:
            return label(data[key])
    return None


def record(db, data):
    """Record (or extend, or clear) the destinations a housed household accepts."""
    person = _person(db, data)
    if person is None:
        raise ValueError("Unknown application")
    if person.state != "housed":
        raise ValueError("Only housed applicants can pre-arrange a swap")
    allocation = holding(db, person.id)
    if allocation is None:
        raise ValueError("Applicant does not hold a plot")
    origin = plots.get(db, allocation["plot"])
    if origin is None:
        raise ValueError("Applicant's plot is missing")

    reference = _origin_reference(data)
    if reference is not None and reference != allocation["offer"]:
        raise ValueError("Original allocation credential does not match")

    now = clock(data)
    targets, replacing = _targets(data)
    entries = []
    for target_id in targets:
        if target_id == origin.id:
            raise ValueError("Target plot is already held by the applicant")
        target = plots.get(db, target_id)
        if target is None:
            raise ValueError(f"Unknown target plot: {target_id}")
        reasons = policies.incompatibilities(person, target)
        if reasons:
            raise ValueError("Target plot does not meet application conditions: "
                             + ", ".join(reasons))
        target_allocation = holding_for_plot(db, target.id)
        if target_allocation is None:
            raise ValueError("Target plot is not held by another household")
        holder = applications.get(db, target_allocation["applicant"])
        if holder is None or holder.state != "housed":
            raise ValueError("Target plot holder is not active")
        entries.append((
            person.id, origin.id, allocation["offer"], origin.generation,
            _canonical(plot_terms(origin)), person.revision,
            _canonical(application_terms(person)), target.id, target.generation, holder.id,
            target_allocation["offer"], _canonical(plot_terms(target)), now,
        ))

    if replacing:
        db.execute("DELETE FROM swap_consent WHERE applicant=?", (person.id,))
    db.executemany(
        """INSERT INTO swap_consent VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(applicant,target_plot) DO UPDATE SET
               origin_plot=excluded.origin_plot, origin_offer=excluded.origin_offer,
               origin_generation=excluded.origin_generation,
               origin_terms=excluded.origin_terms,
               target_generation=excluded.target_generation,
               application_revision=excluded.application_revision,
               application_terms=excluded.application_terms,
               target_holder=excluded.target_holder, target_offer=excluded.target_offer,
               target_terms=excluded.target_terms, consented_at=excluded.consented_at""",
        entries,
    )
    return view_application(db, person.id, now)


def _reasons(db, entry):
    """Explain why a stored consent no longer reflects the current state.

    A consent stays valid while the household still holds its original plot
    under the same credential, the destination plot is still held by the
    household named in the consent under the same credential, and neither the
    application conditions nor the destination conditions have changed. Plot
    generations are recorded for audit, but only an actual condition, closure,
    ownership, or credential change invalidates a consent.
    """
    reasons = []
    person = applications.get(db, entry["applicant"])
    if person is None or person.state != "housed":
        reasons.append("applicant_not_housed")
    elif (person.revision != entry["application_revision"]
          or _canonical(application_terms(person)) != entry["application_terms"]):
        reasons.append("application_changed")

    origin_allocation = holding(db, entry["applicant"])
    if origin_allocation is None:
        reasons.append("origin_changed")
    elif (origin_allocation["plot"] != entry["origin_plot"]
          or origin_allocation["offer"] != entry["origin_offer"]):
        reasons.append("origin_changed")
    origin = plots.get(db, entry["origin_plot"])
    if origin is None or _canonical(plot_terms(origin)) != entry["origin_terms"]:
        reasons.append("origin_conditions_changed")

    target = plots.get(db, entry["target_plot"])
    if target is None:
        reasons.append("target_changed")
    elif _canonical(plot_terms(target)) != entry["target_terms"]:
        reasons.append("target_conditions_changed")
    if target is not None and not target.open:
        reasons.append("target_closed")
    if person is not None and target is not None and policies.incompatibilities(person, target):
        reasons.append("target_incompatible")

    target_allocation = holding_for_plot(db, entry["target_plot"])
    if target_allocation is None:
        reasons.append("target_changed")
    elif (target_allocation["applicant"] != entry["target_holder"]
          or target_allocation["offer"] != entry["target_offer"]):
        reasons.append("target_changed")
    if target_allocation is not None:
        holder = applications.get(db, target_allocation["applicant"])
        if holder is None or holder.state != "housed":
            reasons.append("target_holder_inactive")
    return sorted(set(reasons))


def _visible_entry(db, entry, with_origin=False):
    reasons = _reasons(db, entry)
    visible = {
        "target_plot": entry["target_plot"],
        "target_holder": entry["target_holder"],
        "target_generation": entry["target_generation"],
        "target_credential": entry["target_offer"],
        "target_conditions": json.loads(entry["target_terms"]),
        "consented_at": entry["consented_at"],
        "valid": not reasons,
        "reasons": reasons,
    }
    if with_origin:
        visible["origin_plot"] = entry["origin_plot"]
        visible["origin_credential"] = entry["origin_offer"]
        visible["origin_generation"] = entry["origin_generation"]
        visible["origin_conditions"] = json.loads(entry["origin_terms"])
    return visible


def view_application(db, identifier, now=None):
    person = applications.get(db, identifier)
    if person is None:
        raise ValueError("Unknown application")
    allocation = holding(db, person.id)
    rows = list(db.execute(
        """SELECT * FROM swap_consent WHERE applicant=? ORDER BY target_plot""",
        (person.id,),
    ))
    consents = [_visible_entry(db, row) for row in rows]
    return {
        "application": person.id,
        "state": person.state,
        "as_of": now,
        "origin_plot": allocation["plot"] if allocation else None,
        "origin_credential": allocation["offer"] if allocation else None,
        "targets": [entry["target_plot"] for entry in consents],
        "valid_targets": [entry["target_plot"] for entry in consents if entry["valid"]],
        "consents": consents,
    }


def view_garden(db, garden):
    garden = label(garden)
    rows = list(db.execute(
        """SELECT swap_consent.* FROM swap_consent
           JOIN application ON application.id=swap_consent.applicant
           WHERE application.garden=? ORDER BY swap_consent.applicant,swap_consent.target_plot""",
        (garden,),
    ))
    return {"garden": garden, "consents": [
        {"applicant": row["applicant"], **_visible_entry(db, row, with_origin=True)}
        for row in rows
    ]}


def valid_edges(db, garden):
    """Map each household to the households whose held plot it validly consents to."""
    rows = list(db.execute(
        """SELECT swap_consent.* FROM swap_consent
           JOIN application ON application.id=swap_consent.applicant
           WHERE application.garden=?""", (label(garden),),
    ))
    edges = {}
    for row in rows:
        if _reasons(db, row):
            continue
        edges.setdefault(row["applicant"], set()).add(row["target_holder"])
    return edges


def _cycles(edges):
    """All directed 2- and 3-rings, canonicalized to start at the smallest id."""
    found = {}
    for first in sorted(edges):
        for second in sorted(edges[first]):
            if first < second and first in edges.get(second, ()):
                found[frozenset((first, second))] = (first, second)
    for first in sorted(edges):
        for second in sorted(edges[first]):
            for third in sorted(edges.get(second, ())):
                if len({first, second, third}) != 3 or first not in edges.get(third, ()):
                    continue
                cycle = (first, second, third)
                start = min(cycle)
                rotated = cycle[cycle.index(start):] + cycle[:cycle.index(start)]
                key = frozenset(cycle)
                if key not in found or rotated < found[key]:
                    found[key] = rotated
    return sorted(found.values())


def _components(cycles):
    parent = {}

    def find(node):
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(left, right):
        left, right = find(left), find(right)
        if left != right:
            parent[right] = left

    for cycle in cycles:
        for node in cycle[1:]:
            union(cycle[0], node)
    groups = {}
    for cycle in cycles:
        for node in cycle:
            groups.setdefault(find(node), set()).add(node)
    return [groups[key] for key in sorted(groups, key=lambda key: min(groups[key]))]


def _solution_key(covered, cycles):
    """Higher coverage, then fewer rings, then a stable lexicographic tie-break."""
    return (-covered, len(cycles), tuple(sorted(cycles)))


def _solve_component(nodes, by_node):
    """Exact maximum-coverage ring packing inside one connected component.

    The search branches on whether a chosen household stays put or joins one
    of its feasible rings, memoizing the remaining household set. A call
    budget guards against pathological density; callers fall back to the
    greedy packer when it is exhausted.
    """
    memo = {}
    budget = [200000]

    def solve(available):
        if available in memo:
            return memo[available]
        budget[0] -= 1
        if budget[0] <= 0:
            raise _BudgetExceeded
        options = []
        for node in available:
            feasible = [cycle for cycle in by_node.get(node, ()) if set(cycle) <= available]
            if feasible:
                options.append((len(feasible), node, feasible))
        if not options:
            result = (0, frozenset())
        else:
            _, node, feasible = min(options)
            best = solve(frozenset(available - {node}))
            for cycle in feasible:
                covered, chosen = solve(frozenset(available - set(cycle)))
                proposal = (covered + len(cycle), chosen | {cycle})
                if _solution_key(*proposal) < _solution_key(*best):
                    best = proposal
            result = best
        memo[available] = result
        return result

    try:
        return solve(frozenset(nodes))[1]
    except _BudgetExceeded:
        return None


def _exact_with_decomposition(component, cycles, by_node):
    """Try the exact packer on the whole component, then on its pieces.

    Dense components defeat the exact search's branching, but their maximal
    ring-disjoint pieces are usually small; packing each piece exactly and
    merging still covers at least the greedy result. The better of the two
    candidates wins.
    """
    candidates = []
    if len(component) <= COMPONENT_LIMIT:
        whole = _solve_component(component, by_node)
        if whole is not None:
            candidates.append(whole)
    if len(component) <= DECOMPOSE_LIMIT:
        pieces = _components(_maximal_rings(component, cycles))
        if len(pieces) > 1 or (pieces and len(pieces[0]) <= COMPONENT_LIMIT):
            merged = []
            viable = True
            for piece in pieces:
                packed = _solve_component(piece, by_node)
                if packed is None or len(piece) > COMPONENT_LIMIT:
                    viable = False
                    break
                merged.extend(packed)
            if viable:
                candidates.append(merged)
    return min(candidates, key=_pack_totals) if candidates else None


def _maximal_rings(nodes, cycles):
    """Keep only rings within the component that no larger ring contains."""
    scope = set(nodes)
    keys = {frozenset(cycle) for cycle in cycles if set(cycle) <= scope}
    kept = []
    for key in keys:
        contained = any(len(other) > len(key) and key <= other for other in keys)
        if not contained:
            kept.append(tuple(sorted(key)))
    return kept


def _greedy_component(nodes, cycles):
    """Deterministic fallback for very large components; still covers over half."""
    remaining = set(nodes)
    chosen = []
    while True:
        options = [cycle for cycle in cycles if set(cycle) <= remaining]
        if not options:
            return chosen
        pick = min(options, key=lambda cycle: (-len(cycle), tuple(sorted(cycle))))
        chosen.append(pick)
        remaining.difference_update(pick)


def select_cycles(edges):
    """Choose vertex-disjoint rings covering the most households.

    Only rings of two or three households are considered. Ties on coverage
    prefer fewer rings, then the lexicographically smallest set of household
    identities, so the same consents always settle the same way.
    """
    cycles = _cycles(edges)
    by_node = {}
    for cycle in cycles:
        for node in cycle:
            by_node.setdefault(node, []).append(cycle)
    chosen = []
    for component in _components(cycles):
        exact = _exact_with_decomposition(component, cycles, by_node)
        greedy = _greedy_component(component, cycles)
        if exact is not None and _pack_totals(exact)[1] <= _pack_totals(greedy)[1]:
            chosen.extend(exact)
        else:
            chosen.extend(greedy)
    return sorted(chosen, key=lambda cycle: tuple(sorted(cycle)))


def plan(db, garden):
    """Return the rings a settlement would transfer, without transferring."""
    garden = label(garden)
    edges = valid_edges(db, garden)
    selected = select_cycles(edges)
    rings = []
    for ring in selected:
        ring_plots = []
        for node in ring:
            allocation = holding(db, node)
            if allocation is None:
                raise ValueError("Consenting household no longer holds a plot")
            ring_plots.append(allocation["plot"])
        rings.append({"applicants": list(ring), "plots": ring_plots})
    return {
        "garden": garden,
        "edges": {node: sorted(targets) for node, targets in sorted(edges.items())},
        "cycles": rings,
        "cycle_count": len(rings),
        "households": sum(len(ring) for ring in selected),
        "swapped_applicants": sorted(node for ring in selected for node in ring),
    }


def preview(db, data):
    garden = data.get("garden")
    if garden is None:
        person = _person(db, data)
        garden = person.garden if person is not None else None
    if garden is None:
        raise ValueError("Provide a garden")
    return plan(db, garden)


def _garden_housed(db, garden):
    return [row["id"] for row in db.execute(
        """SELECT id FROM application WHERE garden=? AND state='housed' ORDER BY id""",
        (garden,),
    )]


def _settle(db, data, settlement):
    garden = label(data["garden"])
    now = clock(data)
    selected = select_cycles(valid_edges(db, garden))

    rings = []
    swapped = []
    for number, ring in enumerate(selected, 1):
        holdings = {}
        for node in ring:
            allocation = holding(db, node)
            if allocation is None:
                raise ValueError("Consenting household no longer holds a plot")
            holdings[node] = allocation
        transfers = []
        for position, node in enumerate(ring):
            following = ring[(position + 1) % len(ring)]
            target = plots.get(db, holdings[following]["plot"])
            if target is None:
                raise ValueError("Target plot disappeared during settlement")
            transfers.append({
                "applicant": node,
                "from_plot": holdings[node]["plot"],
                "to_plot": target.id,
                "origin_plot": holdings[node]["plot"],
                "target_plot": target.id,
                "prior_credential": holdings[node]["offer"],
                "credential": credential(settlement, node, target.id),
                "target_generation": target.generation,
            })
        rings.append(transfers)
        swapped.extend(ring)

    involved = set(swapped)
    db.execute(
        """INSERT INTO swap_settlement
           (settlement_id,garden,at,households,cycles,response) VALUES(?,?,?,?,?,?)""",
        (settlement, garden, now, len(swapped), len(rings), "{}"),
    )
    for node in sorted(involved):
        db.execute("DELETE FROM occupier WHERE applicant=?", (node,))

    flat = []
    for number, transfers in enumerate(rings, 1):
        for position, transfer in enumerate(transfers, 1):
            plots.allot(db, plots.get(db, transfer["to_plot"]), transfer["applicant"],
                        now, transfer["credential"])
            db.execute(
                """INSERT INTO swap_transfer
                   (settlement_id,applicant,plot,prior_plot,prior_offer,credential,
                    accepted_at,cycle,position) VALUES(?,?,?,?,?,?,?,?,?)""",
                (settlement, transfer["applicant"], transfer["to_plot"],
                 transfer["from_plot"], transfer["prior_credential"],
                 transfer["credential"], now, number, position),
            )
            flat.append(transfer)

    unchanged = [identifier for identifier in _garden_housed(db, garden)
                 if identifier not in involved]

    response = {
        "settlement": settlement,
        "garden": garden,
        "at": now,
        "households": len(swapped),
        "swapped": sorted(swapped),
        "swapped_applicants": sorted(swapped),
        "swapped_count": len(swapped),
        "cycle_count": len(rings),
        "cycles": [
            {
                "applicants": [transfer["applicant"] for transfer in transfers],
                "plots": [transfer["from_plot"] for transfer in transfers],
                "targets": [transfer["to_plot"] for transfer in transfers],
                "credentials": [transfer["credential"] for transfer in transfers],
                "transfers": transfers,
            }
            for transfers in rings
        ],
        "transfers": flat,
        "unchanged": unchanged,
        "remaining": unchanged,
    }
    db.execute("UPDATE swap_settlement SET response=? WHERE settlement_id=?",
               (_canonical(response), settlement))
    return response


def settle(db, data):
    """Transfer every selected ring in one transaction; retries return the stored result."""
    explicit = settlement_identifier(data)
    if explicit is None and "garden" in data:
        stamp = next((data[key] for key in CLOCK_KEYS if key in data), None)
        if stamp is None:
            raise ValueError("A settlement identifier is required")
        explicit = "auto-" + sha256(f"{label(data['garden'])}\x1f{stamp}".encode()).hexdigest()[:24]
    if explicit is None:
        raise ValueError("A settlement identifier is required")
    previous = db.execute("SELECT * FROM swap_settlement WHERE settlement_id=?",
                          (explicit,)).fetchone()
    if previous is not None:
        if "garden" in data and label(data["garden"]) != previous["garden"]:
            raise ValueError("Settlement identifier was used for another garden")
        return json.loads(previous["response"])
    if "garden" not in data:
        raise ValueError("Unknown swap settlement")
    return _settle(db, data, explicit)


def read_settlement(db, data):
    """Return the stored settlement result and its issued credentials."""
    explicit = settlement_identifier(data)
    if explicit is None:
        raise ValueError("A settlement identifier is required")
    row = db.execute("SELECT * FROM swap_settlement WHERE settlement_id=?",
                     (explicit,)).fetchone()
    if row is None:
        raise ValueError("Unknown swap settlement")
    stored = json.loads(row["response"])
    credentials = [dict(record) for record in db.execute(
        """SELECT credential,applicant,plot,prior_plot,prior_offer,accepted_at
           FROM swap_transfer WHERE settlement_id=? ORDER BY cycle,position""",
        (explicit,),
    )]
    for record in credentials:
        record["prior_credential"] = record.pop("prior_offer")
    return {**stored, "stored": True, "settlement": explicit,
            "garden": row["garden"], "at": row["at"],
            "households": row["households"], "cycle_count": row["cycles"],
            "credentials": credentials}


def settlements(db, data):
    """List committed settlements for a garden, newest first."""
    garden = label(data["garden"])
    limit = bounded(data.get("limit", 25), 1, 100)
    rows = [dict(row) for row in db.execute(
        """SELECT settlement_id,garden,at,households,cycles FROM swap_settlement
           WHERE garden=? ORDER BY at DESC,settlement_id DESC LIMIT ?""",
        (garden, limit),
    )]
    return {"garden": garden, "settlements": rows}


def read_credential(db, data):
    reference = None
    for key in ("credential", "offer", "invitation", "allocation", "reference"):
        if key in data:
            reference = label(data[key])
            break
    if reference is None:
        raise ValueError("A swap credential is required")
    row = db.execute("SELECT * FROM swap_transfer WHERE credential=?",
                     (reference,)).fetchone()
    if row is None:
        raise ValueError("Unknown swap credential")
    return {
        "credential": row["credential"],
        "settlement": row["settlement_id"],
        "applicant": row["applicant"],
        "plot": row["plot"],
        "prior_plot": row["prior_plot"],
        "prior_credential": row["prior_offer"],
        "accepted_at": row["accepted_at"],
        "cycle": row["cycle"],
        "position": row["position"],
    }


def read_consents(db, data):
    if "application" in data or "applicant" in data:
        return view_application(db, data.get("application", data.get("applicant")))
    person = _person(db, data)
    if person is not None:
        return view_application(db, person.id)
    if "garden" in data:
        return view_garden(db, data["garden"])
    raise ValueError("Provide an application or a garden")


def consent(db, data):
    """Record destinations when provided, otherwise read recorded consents."""
    has_target = any(key in data for key in (*TARGET_KEYS, *SINGULAR_TARGET_KEYS))
    if has_target or any(key in data for key in ("replace", "append", "keep")):
        return record(db, data)
    return read_consents(db, data)


def settlement(db, data):
    """Settle when a garden and business time are supplied; otherwise read back."""
    if "garden" in data and any(key in data for key in CLOCK_KEYS):
        return settle(db, data)
    return read_settlement(db, data)
