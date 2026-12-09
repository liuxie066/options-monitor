from copy import deepcopy
from datetime import date
from hashlib import sha256
import json

import pytest

from domain.domain.withdrawal_reserve import correct, reconcile, reserve_summary, safe_after_save_failure


TODAY = date(2026, 11, 26)
SOURCE = dict(record_id="pm1", account="lx", broker="富途", currency="HKD",
              flow_date="2026-11-25", amount="-10000")
FLOW = dict(cashflow_id="flow1", currency="HKD", cashflow_type="其他", cashflow_remark="",
            cashflow_direction="OUT", cashflow_amount="-10000", clearing_date="2026-11-25")


def run(previous=None, sources=None, flows=None, **kwargs):
    return reconcile(previous, [SOURCE] if sources is None else sources,
                     [] if flows is None else flows, today=TODAY, account="lx",
                     binding="futu:REAL:123", flow_complete=True, funds_usable=True, **kwargs)




@pytest.mark.parametrize("change", [{"account": "sy"}])
def test_settled_financial_revision_blocks_instead_of_guessing_difference(change):
    settled = run(flows=[FLOW])
    changed = run(settled, sources=[{**SOURCE, **change}], flows=[FLOW])
    assert reserve_summary(changed)["status"] == "unavailable"
    assert changed["claimed"] == settled["claimed"]


def test_remark_change_is_not_financial_revision():
    settled = run(flows=[FLOW])
    assert run(settled, sources=[{**SOURCE, "remark": "new note"}])["records"] == settled["records"]


def test_new_and_increased_reserve_save_failure_cannot_use_old_balance():
    empty = run(sources=[])
    assert not safe_after_save_failure(empty, run(empty))
    pending = run()
    assert not safe_after_save_failure(pending, run(pending, sources=[{**SOURCE, "amount": "-20000"}]))
    assert safe_after_save_failure(pending, run(pending, flows=[FLOW]))


@pytest.mark.parametrize("flow", [{**FLOW, "cashflow_type": "基金申购"},
                                 {**FLOW, "cashflow_remark": "Opt ASS-P"},
                                 {**FLOW, "currency": "USD"}])
def test_other_transactions_never_release(flow):
    assert reserve_summary(run(flows=[flow]))["reserved_by_currency"] == {"HKD": 10000}




def test_restore_is_manual_and_source_deletion_is_not_cancellation():
    settled = run(flows=[FLOW])
    restored = correct(settled, record_id="pm1", action="restore", flow_ids=[], flows={},
                       today=TODAY, reason="wrong match")
    assert run(restored, flows=[FLOW])["records"]["pm1"]["status"] == "manual"
    assert not safe_after_save_failure(settled, restored)
    assert reserve_summary(run(settled, sources=[]))["status"] == "unavailable"






def test_manual_principal_plus_fee_and_disputed_claim_transfer():
    source = {**SOURCE, "amount": "-10020"}
    fee = {**FLOW, "cashflow_id": "fee1", "cashflow_type": "手续费", "cashflow_amount": "-20"}
    pending = run(sources=[source], flows=[FLOW, fee])
    assert reserve_summary(pending)["reserved_by_currency"] == {"HKD": 10020}
    settled = correct(pending, record_id="pm1", action="settle", flow_ids=["flow1", "fee1"],
                      flows={"flow1": FLOW, "fee1": fee}, today=TODAY, reason="verified receipt")
    restored = correct(settled, record_id="pm1", action="restore", flow_ids=[], flows={},
                       today=TODAY, reason="wrong source")
    second = {**source, "record_id": "pm2"}
    two = run(restored, sources=[source, second], flows=[FLOW, fee])
    moved = correct(two, record_id="pm2", action="settle", flow_ids=["flow1", "fee1"],
                    flows={"flow1": FLOW, "fee1": fee}, today=TODAY, reason="verified owner")
    assert moved["claimed"] == {"flow1": "pm2", "fee1": "pm2"}
    assert reserve_summary(moved)["reserved_by_currency"] == {"HKD": 10020}




def test_deleted_settled_source_can_be_explicitly_cancelled_with_claim_preserved():
    settled = run(flows=[FLOW])
    assert settled["records"]["pm1"]["status"] == "settled"
    missing = run(settled, sources=[], flows=[FLOW])
    record = missing["records"]["pm1"]
    assert record["source_missing"] is True
    assert record["flows"] == ["flow1"]
    assert missing["claimed"] == {"flow1": "pm1"}
    assert reserve_summary(missing)["reason"] == "withdrawal_source_conflict"
    assert reserve_summary(missing)["reserved_by_currency"] == {"HKD": 10000}

    # A missing source cannot be restored or settled using its historical amount.
    for action in ("restore", "settle"):
        with pytest.raises(ValueError, match="current PM record missing"):
            correct(missing, record_id="pm1", action=action, flow_ids=["flow1"],
                    flows={"flow1": FLOW}, today=TODAY, reason="source removed")

    cancelled = correct(missing, record_id="pm1", action="cancel", flow_ids=[], flows={},
                        today=TODAY, reason="explicitly confirmed cancellation after PM deletion")
    assert cancelled["records"]["pm1"]["status"] == "cancelled"
    assert cancelled["records"]["pm1"]["source"] == record["source"]
    assert cancelled["claimed"] == missing["claimed"]
    assert missing["records"]["pm1"]["status"] == "conflict"
    reread = run(cancelled, sources=[], flows=[FLOW])
    assert reread["records"]["pm1"]["status"] == "cancelled"
    assert reread["claimed"] == {"flow1": "pm1"}
    assert reserve_summary(reread)["status"] == "available"
    assert reserve_summary(reread)["reserved_by_currency"] == {}


def test_conflict_reversion_restores_current_pm_amount():
    settled = run(sources=[{**SOURCE, "amount": "-20000"}], flows=[{**FLOW, "cashflow_amount": "-20000"}])
    changed = run(settled, sources=[SOURCE])
    reverted = run(changed, sources=[{**SOURCE, "amount": "-20000"}])
    restored = correct(reverted, record_id="pm1", action="restore", flow_ids=[], flows={}, today=TODAY, reason="current PM")
    assert reserve_summary(restored)["reserved_by_currency"] == {"HKD": 20000}


def test_provisional_claim_does_not_hide_new_competitor():
    provisional = reconcile(None, [SOURCE], [FLOW], today=TODAY, account="lx", binding="futu:REAL:123",
                            flow_complete=True, funds_usable=False)
    next_state = run(provisional, sources=[SOURCE, {**SOURCE, "record_id": "pm2"}], flows=[FLOW])
    assert reserve_summary(next_state)["reserved_by_currency"] == {"HKD": 20000}
    assert next_state["records"]["pm1"]["status"] != "settled"


def test_provisional_claim_cannot_silently_change_flow():
    provisional = reconcile(None, [SOURCE], [FLOW], today=TODAY, account="lx", binding="futu:REAL:123",
                            flow_complete=True, funds_usable=False)
    next_state = run(provisional, flows=[{**FLOW, "cashflow_id": "replacement"}])
    assert next_state["records"]["pm1"]["flows"] == ["flow1"]
    assert next_state["records"]["pm1"]["status"] != "settled"


def test_disputed_claim_can_be_manually_transferred_after_original_cancelled():
    restored = correct(run(flows=[FLOW]), record_id="pm1", action="restore", flow_ids=[], flows={}, today=TODAY, reason="wrong match")
    cancelled = correct(restored, record_id="pm1", action="cancel", flow_ids=[], flows={}, today=TODAY, reason="cancelled")
    both = run(cancelled, sources=[SOURCE, {**SOURCE, "record_id": "pm2"}], flows=[FLOW])
    moved = correct(both, record_id="pm2", action="settle", flow_ids=["flow1"], flows={"flow1": FLOW}, today=TODAY, reason="verified owner")
    assert moved["claimed"] == {"flow1": "pm2"}




def test_money_scale_change_is_not_financial_revision():
    settled = run(flows=[FLOW])
    changed = run(settled, sources=[{**SOURCE, "amount": "-10000.0"}])
    assert changed["records"]["pm1"]["status"] == "settled"


# Expected values below deliberately do not use the production normalizer,
# fingerprint or reconciliation helpers: this is the pre-refactor contract.
def expected_source(**changes):
    return {**SOURCE, "amount": "-10000.00", **changes}


def expected_record(source=None, *, status="pending", flows=(), **evidence):
    source = expected_source() if source is None else source
    version = sha256(json.dumps(source, sort_keys=True, ensure_ascii=False,
                                separators=(",", ":")).encode()).hexdigest()
    return dict(source=source, version=version, status=status, flows=list(flows), **evidence)


def expected_state(records=None, *, claimed=None, generation=1, **metadata):
    return dict(records={} if records is None else records,
                claimed={} if claimed is None else claimed, operations={},
                binding="futu:REAL:123", covered_since=TODAY.isoformat(),
                generation=generation, **metadata)


@pytest.fixture
def reconcile_snapshot():
    """Use the real entry point and check every input even when it raises."""
    def call(previous=None, sources=None, flows=None, **options):
        sources = [SOURCE] if sources is None else sources
        flows = [] if flows is None else flows
        kwargs = dict(today=TODAY, account="lx", binding="futu:REAL:123",
                      flow_complete=True, funds_usable=True)
        kwargs.update(options)
        before = deepcopy((previous, sources, flows, kwargs))
        try:
            return reconcile(previous, sources, flows, **kwargs)
        finally:
            assert (previous, sources, flows, kwargs) == before
    return call


class TestReconcileCharacterization:
    @pytest.mark.parametrize("covered,day,discovered", [
        (None, "2026-11-19", False),
        (None, "2026-11-20", True),
        (None, "2026-11-26", True),
        (None, "2026-11-27", False),
        ("2026-11-01", "2026-10-31", False),
        ("2026-11-01", "2026-11-01", True),
        ("2026-11-25", "2026-11-20", True),
    ])
    def test_discovery_window(self, reconcile_snapshot, covered, day, discovered):
        previous = None if covered is None else {
            **expected_state(generation="7"), "covered_since": covered,
        }
        source = expected_source(flow_date=day)
        result = reconcile_snapshot(previous, sources=[source])
        assert result == expected_state(
            {"pm1": expected_record(source)} if discovered else {},
            generation=1 if previous is None else 8,
        )

    @pytest.mark.parametrize("changes", [
        {"account": "sy"}, {"broker": "长桥"}, {"amount": "10000"},
    ])
    def test_irrelevant_new_sources_are_ignored(self, reconcile_snapshot, changes):
        assert reconcile_snapshot(sources=[{**SOURCE, **changes}]) == expected_state()

    def test_normalization_metadata_and_detached_output(self, reconcile_snapshot):
        previous = expected_state({"pm1": {
            **expected_record(status="conflict", proposed=expected_source(amount="-12000.0")),
            "source": {**SOURCE, "account": " lx "}, "version": "old-digest",
            "audit": {"notes": ["keep"]},
        }}, generation="9", custom={"nested": [1]})
        previous["operations"] = {"request1": {"receipt": ["keep"]}}
        raw = {**SOURCE, "account": " lx ", "amount": "-10000.0", "remark": "ignored"}
        result = reconcile_snapshot(previous, sources=[raw])
        expected = expected_state({"pm1": expected_record(
            status="conflict", proposed=expected_source(), audit={"notes": ["keep"]},
        )}, generation=10, custom={"nested": [1]})
        expected["operations"] = {"request1": {"receipt": ["keep"]}}
        assert result == expected
        # Neither normalization nor later changes to the result may edit inputs.
        before = deepcopy(previous)
        result["records"]["pm1"]["source"]["amount"] = "-1.00"
        result["records"]["pm1"]["proposed"]["amount"] = "-2.00"
        result["records"]["pm1"]["flows"].append("new")
        result["records"]["pm1"]["audit"]["notes"].append("new")
        result["operations"]["request1"]["receipt"].append("new")
        result["custom"]["nested"].append(2)
        assert previous == before
        assert raw == {**SOURCE, "account": " lx ", "amount": "-10000.0", "remark": "ignored"}

    @pytest.mark.parametrize("changes,conflict", [
        ({"amount": "-12000.00"}, False),
        ({"flow_date": "2026-10-01"}, False),
        ({"account": "sy"}, True),
        ({"broker": "长桥"}, True),
        ({"currency": "USD"}, True),
        ({"amount": "10000.00"}, True),
    ])
    def test_pending_source_revision(self, reconcile_snapshot, changes, conflict):
        previous = expected_state({"pm1": expected_record()})
        revised = expected_source(**changes)
        expected = expected_record(status="conflict", proposed=revised) if conflict else expected_record(revised)
        assert reconcile_snapshot(previous, sources=[revised]) == expected_state({"pm1": expected}, generation=2)

    @pytest.mark.parametrize("amount,status", [("-10000", "pending"), ("-12000", "settled")])
    def test_source_revision_precedes_candidate_matching(self, reconcile_snapshot, amount, status):
        revised = expected_source(amount="-12000.00")
        previous = expected_state({"pm1": expected_record()})
        assert reconcile_snapshot(previous, sources=[revised], flows=[{**FLOW, "cashflow_amount": amount}]) == expected_state({
            "pm1": expected_record(revised, status=status, flows=["flow1"] if status == "settled" else []),
        }, claimed={"flow1": "pm1"} if status == "settled" else {}, generation=2)

    def test_missing_source_retains_normalized_historical_proposal(self, reconcile_snapshot):
        previous = expected_state({"pm1": expected_record(
            status="conflict", proposed={**SOURCE, "amount": "-12000.0", "remark": "not financial"},
        )})
        assert reconcile_snapshot(previous, sources=[]) == expected_state({"pm1": expected_record(
            status="conflict", proposed=expected_source(amount="-12000.00"), source_missing=True,
        )}, generation=2)

    @pytest.mark.parametrize("status,flow_ids", [
        ("pending", ["flow1"]), ("matched", ["flow1"]),
        ("settled", ["flow1"]), ("manual", []), ("cancelled", []),
    ])
    def test_revision_preserves_decision_and_claim_evidence(self, reconcile_snapshot, status, flow_ids):
        claimed = {"flow1": "pm1"}
        previous = expected_state({"pm1": expected_record(status=status, flows=flow_ids)}, claimed=claimed)
        revised = expected_source(amount="-12000.00")
        assert reconcile_snapshot(previous, sources=[revised], flows=[FLOW]) == expected_state({
            "pm1": expected_record(status="conflict", flows=flow_ids, proposed=revised),
        }, claimed=claimed, generation=2)

    @pytest.mark.parametrize("status", ["pending", "matched", "settled", "manual", "cancelled", "conflict"])
    def test_disappearance_and_reappearance(self, reconcile_snapshot, status):
        previous = expected_state({"pm1": expected_record(status=status, flows=["flow1"])},
                                  claimed={"flow1": "pm1"})
        missing = reconcile_snapshot(previous, sources=[], flows=[FLOW])
        record = expected_record(status=status, flows=["flow1"])
        if status != "cancelled":
            record.update(status="conflict", source_missing=True)
        assert missing == expected_state({"pm1": record}, claimed={"flow1": "pm1"}, generation=2)
        reappeared = reconcile_snapshot(missing, flows=[FLOW])
        record = expected_record(status="cancelled", flows=["flow1"]) if status == "cancelled" else expected_record(
            status="conflict", flows=["flow1"], proposed=expected_source(),
        )
        assert reappeared == expected_state({"pm1": record}, claimed={"flow1": "pm1"}, generation=3)

    def test_foreign_owner_outside_window_and_conflict_reversion(self, reconcile_snapshot):
        old_source = expected_source(flow_date="2026-10-01")
        shadow = reconcile_snapshot(sources=[old_source], foreign_record_ids={"pm1"}, flows=[FLOW])
        assert shadow == expected_state({"pm1": expected_record(
            old_source, status="conflict", foreign_owner=True, proposed=old_source,
        )})
        # The flag may disappear, but conflict is sticky and proposed tracks PM.
        revised = expected_source(amount="-12000.00")
        changed = reconcile_snapshot(shadow, sources=[revised])
        assert changed == expected_state({"pm1": expected_record(
            old_source, status="conflict", proposed=revised,
        )}, generation=2)
        assert reconcile_snapshot(changed, sources=[old_source]) == expected_state({"pm1": expected_record(
            old_source, status="conflict", proposed=old_source,
        )}, generation=3)

    def test_foreign_owner_overrides_existing_settlement(self, reconcile_snapshot):
        previous = expected_state({"pm1": expected_record(status="settled", flows=["flow1"])},
                                  claimed={"flow1": "pm1"})
        revised = expected_source(amount="-12000.00")
        assert reconcile_snapshot(previous, sources=[revised], foreign_record_ids={"pm1"}, flows=[FLOW]) == expected_state({
            "pm1": expected_record(status="conflict", flows=["flow1"], proposed=revised, foreign_owner=True),
        }, claimed={"flow1": "pm1"}, generation=2)

    @pytest.mark.parametrize("complete", [False, True])
    @pytest.mark.parametrize("usable", [False, True])
    def test_completeness_funds_and_identical_flow_deduplication(self, reconcile_snapshot, complete, usable):
        status = ("settled" if usable else "matched") if complete else "pending"
        assert reconcile_snapshot(flows=[FLOW, dict(FLOW)], flow_complete=complete, funds_usable=usable) == expected_state({
            "pm1": expected_record(status=status, flows=["flow1"] if complete else []),
        }, claimed={"flow1": "pm1"} if complete else {})

    @pytest.mark.parametrize("changes,eligible", [
        ({"cashflow_type": kind}, True) for kind in
        ("其他", "出金", "银行转出", "银行提款", "提款", "Withdrawal", "Bank Withdrawal")
    ] + [
        ({"cashflow_type": " Bank Withdrawal "}, True),
        ({"cashflow_type": "手续费"}, False),
        ({"cashflow_type": "unknown"}, False),
        ({"cashflow_type": ""}, False),
        ({"cashflow_direction": "IN"}, False),
        ({"currency": "USD"}, False),
        ({"clearing_date": "2026-11-24"}, False),
        ({"clearing_date": "2026-11-26"}, True),
        ({"clearing_date": "2026-11-27"}, False),
        ({"clearing_date": "bad-date"}, False),
        ({"cashflow_amount": "-9999.00"}, False),
        ({"cashflow_amount": "10000"}, False),
        ({"cashflow_amount": "-10000.001"}, False),
        ({"cashflow_amount": "NaN"}, False),
        ({"cashflow_amount": "not-money"}, False),
        ({"cashflow_amount": True}, False),
    ] + [
        ({"cashflow_remark": remark}, False) for remark in
        ("FUND transfer", "Opt ASS-P", "assignment", "subscription", "交易", "申购", "指派", "兑换", "EXCHANGE")
    ])
    def test_automatic_flow_policy(self, reconcile_snapshot, changes, eligible):
        assert reconcile_snapshot(flows=[{**FLOW, **changes}]) == expected_state({
            "pm1": expected_record(status="settled" if eligible else "pending", flows=["flow1"] if eligible else []),
        }, claimed={"flow1": "pm1"} if eligible else {})

    def test_flow_identity_is_string_key(self, reconcile_snapshot):
        assert reconcile_snapshot(flows=[{**FLOW, "cashflow_id": 7}]) == expected_state({
            "pm1": expected_record(status="settled", flows=["7"]),
        }, claimed={"7": "pm1"})

    @pytest.mark.parametrize("record_count,flow_count", [(1, 2), (2, 1), (2, 2)])
    def test_ambiguous_equal_amounts_remain_pending(self, reconcile_snapshot, record_count, flow_count):
        sources = [expected_source(record_id=f"pm{i + 1}") for i in range(record_count)]
        flows = [{**FLOW, "cashflow_id": f"flow{i + 1}"} for i in range(flow_count)]
        assert reconcile_snapshot(sources=sources, flows=flows) == expected_state({
            source["record_id"]: expected_record(source) for source in sources
        })

    @pytest.mark.parametrize("reverse_sources", [False, True])
    @pytest.mark.parametrize("reverse_flows", [False, True])
    def test_global_candidates_are_not_greedily_reduced(self, reconcile_snapshot, reverse_sources, reverse_flows):
        # early has two choices, late has only late-flow. No edge is globally
        # unique in both directions; an unrelated amount can still settle.
        early = expected_source(record_id="early")
        late = expected_source(record_id="late", flow_date="2026-11-26")
        independent = expected_source(record_id="independent", amount="-20000.00")
        sources = [early, late, independent]
        flows = [FLOW, {**FLOW, "cashflow_id": "late-flow", "clearing_date": "2026-11-26"},
                 {**FLOW, "cashflow_id": "independent-flow", "cashflow_amount": "-20000"}]
        sources = sources[::-1] if reverse_sources else sources
        flows = flows[::-1] if reverse_flows else flows
        result = reconcile_snapshot(sources=sources, flows=flows)
        assert result == expected_state({
            "early": expected_record(early), "late": expected_record(late),
            "independent": expected_record(independent, status="settled", flows=["independent-flow"]),
        }, claimed={"independent-flow": "independent"})
        assert list(result["records"]) == [source["record_id"] for source in sources]

    @pytest.mark.parametrize("status", ["matched", "settled", "manual", "cancelled", "conflict"])
    @pytest.mark.parametrize("reverse", [False, True])
    def test_claim_owner_and_competing_record(self, reconcile_snapshot, status, reverse):
        previous = expected_state({"pm1": expected_record(status=status, flows=["flow1"])},
                                  claimed={"flow1": "pm1"})
        other = expected_source(record_id="pm2")
        sources = [other, SOURCE] if reverse else [SOURCE, other]
        owner = expected_record(status=status, flows=["flow1"])
        if status == "conflict":
            owner["proposed"] = expected_source()
        assert reconcile_snapshot(previous, sources=sources, flows=[FLOW]) == expected_state({
            "pm1": owner, "pm2": expected_record(other),
        }, claimed={"flow1": "pm1"}, generation=2)

    def test_matched_claim_cannot_be_stolen_when_owner_has_no_candidate(self, reconcile_snapshot):
        owner = expected_source(flow_date="2026-11-26")
        previous = reconcile_snapshot(sources=[owner], flows=[{**FLOW, "clearing_date": "2026-11-26"}],
                                      funds_usable=False)
        other = expected_source(record_id="pm2")
        assert reconcile_snapshot(previous, sources=[owner, other], flows=[FLOW]) == expected_state({
            "pm1": expected_record(owner, status="matched", flows=["flow1"]), "pm2": expected_record(other),
        }, claimed={"flow1": "pm1"}, generation=2)

    @pytest.mark.parametrize("flows,complete,status", [
        ([FLOW], True, "settled"), ([FLOW], False, "matched"), ([], True, "matched"),
        ([{**FLOW, "cashflow_id": "replacement"}], True, "matched"),
        ([FLOW, {**FLOW, "cashflow_id": "replacement"}], True, "matched"),
    ])
    def test_matched_record_requires_same_unique_flow(self, reconcile_snapshot, flows, complete, status):
        previous = expected_state({"pm1": expected_record(status="matched", flows=["flow1"])},
                                  claimed={"flow1": "pm1"})
        assert reconcile_snapshot(previous, flows=flows, flow_complete=complete) == expected_state({
            "pm1": expected_record(status=status, flows=["flow1"]),
        }, claimed={"flow1": "pm1"}, generation=2)

    @pytest.mark.parametrize("reverse_sources", [False, True])
    @pytest.mark.parametrize("reverse_flows", [False, True])
    def test_unique_claims_follow_source_insertion_order(self, reconcile_snapshot, reverse_sources, reverse_flows):
        other = expected_source(record_id="pm2", amount="-20000.00")
        sources = [other, SOURCE] if reverse_sources else [SOURCE, other]
        flows = [FLOW, {**FLOW, "cashflow_id": "flow2", "cashflow_amount": "-20000"}]
        result = reconcile_snapshot(sources=sources, flows=flows[::-1] if reverse_flows else flows)
        assert result == expected_state({
            "pm1": expected_record(status="settled", flows=["flow1"]),
            "pm2": expected_record(other, status="settled", flows=["flow2"]),
        }, claimed={"flow1": "pm1", "flow2": "pm2"})
        assert list(result["records"]) == [row["record_id"] for row in sources]
        assert list(result["claimed"]) == (["flow2", "flow1"] if reverse_sources else ["flow1", "flow2"])

    @pytest.mark.parametrize("complete", [False, True])
    @pytest.mark.parametrize("flows", [
        [{}], [{**FLOW, "cashflow_id": None}], [{**FLOW, "cashflow_id": ""}],
        [{**FLOW, "cashflow_id": 0}],
        [FLOW, {**FLOW, "cashflow_amount": "-20000"}],
        [FLOW, {**FLOW, "cashflow_remark": "different evidence"}],
        [{**FLOW, "cashflow_id": 7}, {**FLOW, "cashflow_id": "7"}],
    ])
    def test_invalid_flow_identity_even_if_incomplete(self, reconcile_snapshot, flows, complete):
        with pytest.raises(ValueError) as error:
            reconcile_snapshot(flows=flows, flow_complete=complete)
        assert type(error.value) is ValueError
        assert error.value.args == ("invalid or conflicting cash flow identity",)

    @pytest.mark.parametrize("sources,message", [
        ([SOURCE, dict(SOURCE)], "duplicate PM record"),
        ([{**SOURCE, "account": "sy"}] * 2, "duplicate PM record"),
        ([SOURCE, {**SOURCE, "record_id": " pm1 "}], "duplicate PM record"),
        ([SOURCE, {**SOURCE, "amount": "bad"}], "invalid money"),
        ([{**SOURCE, "amount": "0"}], "zero cash flow"),
        ([{**SOURCE, "flow_type": "DEPOSIT"}], "cash flow direction conflict"),
        ([{**SOURCE, "currency": "EUR"}], "withdrawal source fields missing"),
    ])
    def test_source_validation_precedes_flow_identity(self, reconcile_snapshot, sources, message):
        with pytest.raises(ValueError) as error:
            reconcile_snapshot(sources=sources, flows=[{}])
        assert type(error.value) is ValueError
        assert error.value.args == (message,)

    @pytest.mark.parametrize("stage,message", [
        ("stored_source", "withdrawal source fields missing"),
        ("stored_proposed", "zero cash flow"),
        ("binding", "withdrawal physical account changed"),
        ("discovery", "Invalid isoformat string: 'bad-date'"),
    ])
    def test_stored_validation_and_binding_precede_new_sources(self, reconcile_snapshot, stage, message):
        previous = expected_state({"pm1": expected_record()})
        if stage == "stored_source":
            previous["records"]["pm1"]["source"] = {}
        if stage == "stored_proposed":
            previous["records"]["pm1"]["proposed"] = {**SOURCE, "amount": "0"}
        if stage != "discovery":
            previous["binding"] = "futu:REAL:different"
        previous["covered_since"] = "bad-date"
        with pytest.raises(ValueError) as error:
            reconcile_snapshot(previous, sources=[{}], flows=[{}])
        assert type(error.value) is ValueError
        assert error.value.args == (message,)

    @pytest.mark.parametrize("reverse", [False, True])
    def test_invalid_sources_fail_in_input_order(self, reconcile_snapshot, reverse):
        sources = [{**SOURCE, "amount": "bad"}, {}]
        with pytest.raises(ValueError) as error:
            reconcile_snapshot(sources=sources[::-1] if reverse else sources, flows=[{}])
        assert type(error.value) is ValueError
        assert error.value.args == (("withdrawal source fields missing" if reverse else "invalid money"),)
