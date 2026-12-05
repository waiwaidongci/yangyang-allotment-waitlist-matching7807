from service.domain import swaps
from tests.allotment_sample import AllotmentCase, GARDEN, parcel, person


def plain(key, **kwargs):
    return parcel(key, zone="plain", **kwargs)


class SwapCase(AllotmentCase):
    """Four housed households on interchangeable plots, plus spare inventory."""

    def setUp(self):
        super().setUp()
        self.run_action("publish-policy", garden=GARDEN, hold_minutes=1000)
        self.plots = ["P1", "P2", "P3", "P4"]
        for key in self.plots:
            self.run_action("publish-plot", **plain(key))
        self.households = ["A", "B", "C", "D"]
        self.enroll(*[person(key) for key in self.households])
        self.round("r1", 100)
        for key in self.households:
            self.run_action("respond", round="r1", application=key, now=101, accept=True)
        # The matching order is deterministic but not alphabetical.
        self.holding = {
            row["applicant"]: row["plot"]
            for row in self.db.execute("SELECT applicant,plot FROM occupier")
        }

    def consent(self, applicant, *targets, now=110, **extra):
        return self.run_action("swap-consent", application=applicant, now=now,
                               targets=list(targets), **extra)

    def settle(self, settlement="s1", now=120):
        return self.run_action("swap-settle", settlement=settlement, garden=GARDEN, now=now)

    def plot_of(self, applicant):
        row = self.db.execute("SELECT plot FROM occupier WHERE applicant=?", (applicant,)).fetchone()
        return row["plot"] if row else None

    def offer_of(self, applicant):
        row = self.db.execute("SELECT offer FROM occupier WHERE applicant=?", (applicant,)).fetchone()
        return row["offer"] if row else None

    def hold_plot(self, key, zone="plain", **kwargs):
        """Publish a plot and house one new household on it."""
        self.run_action("publish-plot", **parcel(key, zone=zone, **kwargs))
        name = f"h{key}"
        self.enroll(person(name, household=f"hold-{key}"))
        self.db.execute("UPDATE application SET state='housed' WHERE id=?", (name,))
        self.db.execute("INSERT INTO occupier VALUES(?,?,?,?)",
                        (key, name, 105, f"hold-{key}-offer"))
        self.holding[name] = key
        return name


class ConsentTests(SwapCase):
    def test_only_housed_households_consent(self):
        self.enroll(person("E"))
        with self.assertRaisesRegex(ValueError, "housed"):
            self.consent("E", self.holding["B"])

    def test_target_already_held_by_applicant_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "already held"):
            self.consent("A", self.holding["A"])

    def test_target_must_meet_original_application_conditions(self):
        # A household needing 30 m² and a raised bed cannot consent to a small,
        # un-raised plot held by someone else.
        self.run_action("publish-plot", plot="P5", garden=GARDEN, zone="plain", area=10)
        self.run_action("publish-plot", plot="P6", garden=GARDEN, zone="plain", area=10)
        self.enroll(person("E", minimum_area=30, raised=True, household="hold-P6"))
        self.db.execute("UPDATE application SET state='housed' WHERE id='E'")
        self.db.execute("INSERT INTO occupier VALUES(?,?,?,?)", ("P6", "E", 106, "hold-P6-offer"))
        self.enroll(person("F", household="hold-P5"))
        self.db.execute("UPDATE application SET state='housed' WHERE id='F'")
        self.db.execute("INSERT INTO occupier VALUES(?,?,?,?)", ("P5", "F", 106, "hold-P5-offer"))
        with self.assertRaisesRegex(ValueError, "conditions"):
            self.consent("E", "P5")
        self.consent("F", self.holding["A"])
        view = self.run_action("swap-consent", application="F")
        self.assertTrue(view["consents"][0]["valid"])

    def test_original_credential_is_checked_when_supplied(self):
        with self.assertRaisesRegex(ValueError, "credential"):
            self.consent("A", self.holding["B"], invitation="offer-wrong")
        view = self.consent("A", self.holding["B"], invitation=self.offer_of("A"))
        self.assertEqual(view["targets"], [self.holding["B"]])
        self.assertEqual(view["origin_credential"], self.offer_of("A"))

    def test_multiple_destinations_are_kept_in_order(self):
        targets = [self.holding["B"], self.holding["C"], self.holding["D"]]
        view = self.consent("A", *targets)
        self.assertEqual(view["targets"], sorted(targets))
        self.assertEqual(view["valid_targets"], sorted(targets))
        self.assertEqual(len(view["consents"]), 3)

    def test_replacing_and_appending_destinations(self):
        self.consent("A", self.holding["B"])
        self.assertEqual(self.run_action("swap-consent", application="A")["targets"],
                         [self.holding["B"]])
        kept = self.consent("A", self.holding["C"])
        self.assertEqual(kept["targets"], sorted([self.holding["B"], self.holding["C"]]))
        replaced = self.consent("A", self.holding["D"], replace=True)
        self.assertEqual(replaced["targets"], [self.holding["D"]])

    def test_consent_view_reports_validity_and_reasons(self):
        self.consent("A", self.holding["B"])
        view = self.run_action("swap-consent", application="A")
        self.assertTrue(view["consents"][0]["valid"])
        self.assertEqual(view["consents"][0]["reasons"], [])

    def test_target_closure_invalidates_consent(self):
        target = self.holding["B"]
        self.consent("A", target)
        self.run_action("publish-plot", **plain(target, expected_generation=1,
                                                open=False, reason="repair"))
        view = self.run_action("swap-consent", application="A")
        self.assertFalse(view["consents"][0]["valid"])
        self.assertIn("target_closed", view["consents"][0]["reasons"])

    def test_target_holder_withdrawal_invalidates_consent(self):
        target = self.holding["B"]
        self.consent("A", target)
        self.run_action("withdraw", application="B", invitation=self.offer_of("B"), now=111)
        view = self.run_action("swap-consent", application="A")
        self.assertFalse(view["consents"][0]["valid"])
        self.assertIn("target_changed", view["consents"][0]["reasons"])

    def test_target_condition_change_invalidates_consent(self):
        target = self.holding["B"]
        self.consent("A", target)
        self.run_action("publish-plot", **plain(target, expected_generation=1, area=30))
        view = self.run_action("swap-consent", application="A")
        self.assertFalse(view["consents"][0]["valid"])
        self.assertIn("target_conditions_changed", view["consents"][0]["reasons"])

    def test_application_condition_change_invalidates_consent(self):
        self.consent("A", self.holding["B"])
        # Editing a waiting application is refused, so revise the stored terms
        # directly: housing already froze the profile the consent was based on.
        self.db.execute("UPDATE application SET revision=revision+1, area=area+5 "
                        "WHERE id='A'")
        view = self.run_action("swap-consent", application="A")
        self.assertFalse(view["consents"][0]["valid"])
        self.assertIn("application_changed", view["consents"][0]["reasons"])

    def test_garden_view_lists_consents_with_origin(self):
        self.consent("A", self.holding["B"])
        view = self.run_action("swap-consent", garden=GARDEN)
        entry = view["consents"][0]
        self.assertEqual(entry["applicant"], "A")
        self.assertEqual(entry["origin_plot"], self.holding["A"])
        self.assertTrue(entry["valid"])

    def test_missing_target_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unknown target"):
            self.consent("A", "no-such-plot")

    def test_unoccupied_target_is_rejected(self):
        self.run_action("publish-plot", **plain("P9"))
        with self.assertRaisesRegex(ValueError, "not held"):
            self.consent("A", "P9")

    def test_duplicate_targets_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "twice"):
            self.consent("A", self.holding["B"], self.holding["B"])


class CycleSelectionTests(SwapCase):
    def test_two_household_ring_is_selected(self):
        self.consent("A", self.holding["B"])
        self.consent("B", self.holding["A"])
        plan = self.run_action("swap-plan", garden=GARDEN)
        self.assertEqual([ring["applicants"] for ring in plan["cycles"]], [["A", "B"]])

    def test_three_household_ring_is_selected(self):
        self.consent("A", self.holding["B"])
        self.consent("B", self.holding["C"])
        self.consent("C", self.holding["A"])
        plan = self.run_action("swap-plan", garden=GARDEN)
        self.assertEqual(plan["cycles"][0]["applicants"], ["A", "B", "C"])

    def test_selection_covers_the_most_households(self):
        # A-B and B-C both possible, plus a disjoint C-D ring; the planner must
        # still cover four households by pairing A-B and C-D.
        self.consent("A", self.holding["B"])
        self.consent("B", self.holding["A"], self.holding["C"])
        self.consent("C", self.holding["B"], self.holding["D"])
        self.consent("D", self.holding["C"])
        plan = self.run_action("swap-plan", garden=GARDEN)
        self.assertEqual(plan["households"], 4)
        used = [applicant for ring in plan["cycles"] for applicant in ring["applicants"]]
        self.assertEqual(len(used), len(set(used)))
        self.assertEqual({tuple(sorted(ring["applicants"])) for ring in plan["cycles"]},
                         {("A", "B"), ("C", "D")})

    def test_six_households_prefer_two_triples_or_three_pairs(self):
        self.consent("A", self.holding["B"], self.holding["C"])
        self.consent("B", self.holding["C"], self.holding["A"])
        self.consent("C", self.holding["A"], self.holding["B"])
        self.consent("D", self.holding["A"])
        plan = self.run_action("swap-plan", garden=GARDEN)
        self.assertEqual(plan["cycle_count"], 1)
        self.assertEqual(plan["cycles"][0]["applicants"], ["A", "B", "C"])

    def test_selected_rings_are_disjoint(self):
        # A directed 4-ring; the plan keeps only disjoint 2- and 3-rings.
        for first, second in (("A", "B"), ("B", "C"), ("C", "D"), ("D", "A")):
            self.consent(first, self.holding[second])
            self.consent(second, self.holding[first])
        selected = swaps.select_cycles(swaps.valid_edges(self.db, GARDEN))
        used = [applicant for ring in selected for applicant in ring]
        self.assertEqual(len(used), len(set(used)))
        self.assertGreaterEqual(len(used), 2)

    def test_ring_requires_consent_both_directions(self):
        self.consent("A", self.holding["B"])
        self.assertEqual(self.run_action("swap-plan", garden=GARDEN)["cycles"], [])

    def test_five_households_with_pairs_and_triple(self):
        spare = self.hold_plot("P5")
        self.consent("A", self.holding["B"])
        self.consent("B", self.holding["A"])
        self.consent("C", self.holding["D"])
        self.consent("D", self.holding["C"])
        self.consent(spare, self.holding["A"])
        plan = self.run_action("swap-plan", garden=GARDEN)
        self.assertEqual(plan["households"], 4)
        self.assertEqual(plan["cycle_count"], 2)

    def test_selector_matches_brute_force_on_small_graphs(self):
        import itertools
        import random

        random.seed(7)

        def brute(edges):
            rings = list(swaps._cycles(edges))
            best = 0
            for size in range(len(rings), 0, -1):
                for combo in itertools.combinations(rings, size):
                    used = set()
                    for ring in combo:
                        if used & set(ring):
                            break
                        used |= set(ring)
                    else:
                        best = max(best, sum(len(ring) for ring in combo))
                if best:
                    break
            return best

        for _ in range(40):
            nodes = [f"N{index}" for index in range(random.randint(4, 7))]
            edges = {node: set() for node in nodes}
            for left in nodes:
                for right in nodes:
                    if left != right and random.random() < 0.45:
                        edges[left].add(right)
            chosen = swaps.select_cycles(edges)
            self.assertEqual(sum(len(ring) for ring in chosen), brute(edges))


class SettlementTests(SwapCase):
    def test_whole_ring_transfers_atomically_and_others_stay(self):
        self.consent("A", self.holding["B"])
        self.consent("B", self.holding["A"])
        result = self.settle()
        self.assertEqual(result["swapped"], ["A", "B"])
        self.assertEqual(result["unchanged"], sorted(["C", "D"]))
        self.assertEqual(self.plot_of("A"), self.holding["B"])
        self.assertEqual(self.plot_of("B"), self.holding["A"])
        self.assertEqual(self.plot_of("C"), self.holding["C"])
        self.assertEqual(self.plot_of("D"), self.holding["D"])

    def test_three_household_ring(self):
        self.consent("A", self.holding["B"])
        self.consent("B", self.holding["C"])
        self.consent("C", self.holding["A"])
        result = self.settle()
        self.assertEqual(result["cycle_count"], 1)
        self.assertEqual(result["households"], 3)
        self.assertEqual(self.plot_of("A"), self.holding["B"])
        self.assertEqual(self.plot_of("B"), self.holding["C"])
        self.assertEqual(self.plot_of("C"), self.holding["A"])

    def test_invalid_consent_is_not_used(self):
        self.consent("A", self.holding["B"])
        self.consent("B", self.holding["A"])
        self.run_action("withdraw", application="B", invitation=self.offer_of("B"), now=115)
        result = self.settle(now=120)
        self.assertEqual(result["swapped"], [])
        self.assertEqual(self.plot_of("A"), self.holding["A"])

    def test_retry_does_not_transfer_twice(self):
        self.consent("A", self.holding["B"])
        self.consent("B", self.holding["A"])
        first = self.settle(now=120)
        second = self.settle(now=130)
        self.assertEqual(first, second)
        self.assertEqual(self.plot_of("A"), self.holding["B"])
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM swap_transfer").fetchone()[0], 2)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM swap_settlement").fetchone()[0], 1)

    def test_settlement_identifier_cannot_move_between_gardens(self):
        self.consent("A", self.holding["B"])
        self.consent("B", self.holding["A"])
        self.settle(settlement="one")
        with self.assertRaisesRegex(ValueError, "another garden"):
            self.run_action("swap-settle", settlement="one", garden="Orchard", now=140)

    def test_readback_returns_stored_result_and_credentials(self):
        self.consent("A", self.holding["B"])
        self.consent("B", self.holding["A"])
        result = self.settle()
        replay = self.run_action("swap-settle", settlement="s1")
        self.assertTrue(replay["stored"])
        self.assertEqual(replay["swapped"], result["swapped"])
        self.assertEqual([(item["applicant"], item["plot"], item["prior_plot"],
                            item["credential"]) for item in replay["credentials"]],
                         [(item["applicant"], item["to_plot"], item["from_plot"],
                           item["credential"]) for item in result["transfers"]])
        record = self.run_action("swap-credential",
                                 credential=result["transfers"][0]["credential"])
        self.assertEqual(record["settlement"], "s1")
        self.assertEqual(record["plot"], result["transfers"][0]["to_plot"])

    def test_settlements_are_listed_by_garden(self):
        self.consent("A", self.holding["B"])
        self.consent("B", self.holding["A"])
        self.settle(now=120)
        listing = self.run_action("swap-settlements", garden=GARDEN)
        self.assertEqual([row["settlement_id"] for row in listing["settlements"]], ["s1"])

    def test_new_credential_is_needed_to_withdraw_after_transfer(self):
        self.consent("A", self.holding["B"])
        self.consent("B", self.holding["A"])
        old = self.offer_of("A")
        result = self.settle(now=120)
        new = next(item["credential"] for item in result["transfers"]
                   if item["applicant"] == "A")
        with self.assertRaisesRegex(ValueError, "required"):
            self.run_action("withdraw", application="A", invitation=old, now=130)
        self.run_action("withdraw", application="A", credential=new, now=130)
        self.assertEqual(self.run_action("application", application="A")["state"], "withdrawn")

    def test_earlier_consent_still_counts_after_another_ring_settles(self):
        # A consents to B's plot; C-D swap first. A's consent survives because
        # neither A's plot, credential, nor B's plot changed, so a later round
        # may pair A and B without re-recording consent.
        self.consent("A", self.holding["B"])
        self.consent("C", self.holding["D"])
        self.consent("D", self.holding["C"])
        first = self.settle("s1", now=120)
        self.assertEqual(first["swapped"], ["C", "D"])
        view = self.run_action("swap-consent", application="A")
        self.assertTrue(view["consents"][0]["valid"])
        self.consent("B", self.plot_of("A"), now=130)
        second = self.settle("s2", now=140)
        self.assertEqual(second["swapped"], ["A", "B"])
        self.assertEqual(self.plot_of("A"), self.holding["B"])
        self.assertEqual(self.plot_of("B"), self.holding["A"])

    def test_later_settlement_honors_earlier_consent_only_while_valid(self):
        self.consent("A", self.holding["B"])
        self.consent("B", self.holding["A"])
        first = self.settle("s1", now=120)
        self.assertEqual(first["swapped"], ["A", "B"])
        second = self.settle("s2", now=140)
        self.assertEqual(second["swapped"], [])
        self.assertEqual(self.plot_of("A"), self.holding["B"])

    def test_each_household_appears_in_at_most_one_transfer(self):
        self.consent("A", self.holding["B"], self.holding["C"])
        self.consent("B", self.holding["A"], self.holding["C"])
        self.consent("C", self.holding["A"], self.holding["B"])
        result = self.settle()
        applicants = [item["applicant"] for item in result["transfers"]]
        plots = [item["to_plot"] for item in result["transfers"]]
        self.assertEqual(len(applicants), len(set(applicants)))
        self.assertEqual(len(plots), len(set(plots)))

    def test_settlement_without_any_valid_consent_is_a_noop(self):
        result = self.settle(now=120)
        self.assertEqual(result["swapped"], [])
        self.assertEqual(result["unchanged"], sorted(self.households))
        for key in self.households:
            self.assertEqual(self.plot_of(key), self.holding[key])
