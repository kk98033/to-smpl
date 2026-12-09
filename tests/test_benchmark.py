from types import SimpleNamespace

import pytest

from smpl_0901.benchmark import distribution, measure


class Pending(Exception): pass
class Unsafe(Exception): pass


class Bridge:
    last_fit_record = {"fit_elapsed_ms": 2.0}
    def process(self, row):
        if row == "pending": raise Pending()
        if row == "unsafe": raise Unsafe()


def clock():
    counter = iter(range(1000))
    return lambda: next(counter) / 1000


def test_warmup_only_excludes_prefix_not_failed_steady_inputs():
    fences = []
    result = measure(["pending", "ok", "unsafe", "ok"], Bridge(), lambda r, i:r,
                     lambda:fences.append(1), warmup_accepted=1,
                     pending=Pending, unsafe=Unsafe, clock=clock())
    assert result["all_records"]["records"] == 4
    assert result["steady_records"] == {"records":2,"unsafe_or_held":1,"accepted":1}
    assert result["synchronized_process_ms_all_steady_outcomes"]["n"] == 2
    assert result["synchronized_process_ms_accepted_only"]["n"] == 1
    assert result["internal_fit_elapsed_ms_accepted_only"]["n"] == 1
    assert result["measurement_available"]
    assert len(fences) == 8
    assert result["offline_accepted_fits_per_s"] < result["offline_processed_records_per_s"]


def test_no_steady_accepted_fit_never_claims_fps():
    result = measure(["pending", "ok"], Bridge(), lambda r,i:r, lambda:None,
                     warmup_accepted=1,pending=Pending,unsafe=Unsafe,clock=clock())
    assert not result["measurement_available"]
    assert result["offline_accepted_fits_per_s"] is None


def test_fatal_errors_are_not_silently_counted_as_rejection():
    def bad_parse(row,index): raise ValueError("bad input")
    with pytest.raises(ValueError, match="bad input"):
        measure([{}],Bridge(),bad_parse,lambda:None,warmup_accepted=0,
                pending=Pending,unsafe=Unsafe,clock=clock())


def test_percentiles_and_empty_samples():
    assert distribution([])["p50"] is None
    assert distribution([1,2,3,4])["p50"] == 2.5
    assert distribution([1,2,3,4])["p95"] == pytest.approx(3.85)
