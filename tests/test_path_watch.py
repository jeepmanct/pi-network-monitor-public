"""Path watch: notice when where loss begins moves to another hop, or that hop becomes a different router."""
import path_watch


def burst(start_ttl, ip3="198.51.100.3"):
    hops = [{"ttl": 2, "ip": "10.9.0.1", "loss": 100}, {"ttl": 3, "ip": ip3, "loss": 0}, {"ttl": 4, "ip": "198.51.100.4", "loss": 0}]
    for h in hops:
        if h["ttl"] >= start_ttl:
            h["loss"] = 60
    return {"t": 1, "gateway": {"ip": "192.168.1.1", "loss": 0}, "hops": hops, "dests": [{"ip": "8.8.8.8", "loss": 60}]}


def run(state, probes, now):
    sent, kept = [], []
    text = path_watch.check(now=now, state=state, probes=probes, notify=sent.append, record=kept.append)
    return text, sent, kept


def test_first_check_sets_the_baseline_and_a_steady_path_says_nothing():
    state = {}
    assert run(state, [burst(3)] * 12, 10_000) == (None, [], [])
    assert state["key"] == {"ttl": 3, "ip": "198.51.100.3"}
    assert run(state, [burst(3)] * 12, 20_000) == (None, [], [])


def test_a_move_must_show_twice_and_is_reported_once():
    state = {"key": {"ttl": 3, "ip": "198.51.100.3"}}
    assert run(state, [burst(4)] * 12, 10_000)[0] is None and state["candidate"]["ttl"] == 4     # once could be chance
    text, sent, kept = run(state, [burst(4)] * 12, 20_000)
    assert text.startswith("Packet loss now most often begins at hop 4 (198.51.100.4), not hop 3 (198.51.100.3): in 12 of 12")
    assert sent == kept == [text] and state["key"]["ttl"] == 4 and "candidate" not in state
    assert run(state, [burst(4)] * 12, 30_000) == (None, [], [])


def test_a_one_off_wobble_is_forgotten():
    state = {"key": {"ttl": 3, "ip": "198.51.100.3"}}
    run(state, [burst(4)] * 12, 10_000)
    assert run(state, [burst(3)] * 12, 20_000)[0] is None and "candidate" not in state
    assert run(state, [burst(4)] * 12, 30_000)[0] is None                                    # starts counting again


def test_a_new_router_at_the_same_hop_is_reported():
    state = {"key": {"ttl": 3, "ip": "198.51.100.3"}}
    run(state, [burst(3, ip3="198.51.100.33")] * 12, 10_000)
    text = run(state, [burst(3, ip3="198.51.100.33")] * 12, 20_000)[0]
    assert text.startswith("Hop 3, where packet loss most often begins, is now a different router: 198.51.100.33 (was 198.51.100.3)")


def test_too_few_bursts_or_too_soon_says_nothing():
    state = {"key": {"ttl": 3, "ip": "198.51.100.3"}}
    assert run(state, [burst(4)] * 5, 10_000)[0] is None and "candidate" not in state
    state = {"key": {"ttl": 3, "ip": "198.51.100.3"}, "checked": 10_000}
    assert run(state, [burst(4)] * 12, 10_600)[0] is None and "candidate" not in state            # under an hour since the last check
