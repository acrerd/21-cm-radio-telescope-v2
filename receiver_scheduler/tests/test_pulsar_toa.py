"""TOAs from folded profiles: the fit, the arrival time, the .tim file, PINT."""
import json
import os
import subprocess

import h5py
import numpy as np
import pytest

import pulsar_fold as PF
import pulsar_toa as T

PINT_PY = "/home/astro/radioconda/envs/pint/bin/python"
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_the_fit_finds_a_sub_bin_shift_and_its_error_is_honest():
    """Monte Carlo: the fitted shift is unbiased and its quoted error matches
    the scatter - the error bars are what a timing fit weights by."""
    tm = T.template(1024, 1e-3, 32e6, 1413e6)
    rng = np.random.default_rng(3)
    true = 0.01234
    k = np.arange(1, 513)
    shifted = np.fft.irfft(np.concatenate([[np.fft.rfft(tm)[0]], np.fft.rfft(tm)[1:] * np.exp(-2j * np.pi * k * true)]), n=1024)
    taus, sig = [], []
    for _ in range(300):
        f = T.fit_shift(0.3 + 0.05 * shifted + 0.004 * rng.standard_normal(1024), tm)
        taus.append(f["tau"]); sig.append(f["sigma_tau"])
    taus, sig = np.array(taus), np.array(sig)
    assert np.mean(taus) == pytest.approx(true, abs=3 * np.std(taus) / np.sqrt(len(taus)))
    assert np.std(taus) / np.mean(sig) == pytest.approx(1.0, abs=0.15)
    assert 1e-4 < np.mean(sig) < 1e-2                              # sub-bin: a bin is 1e-3


def test_a_run_offset_from_the_ephemeris_gives_the_offset_back(tmp_path):
    """A synthetic hour with its pulse 0.02 of a period late of the
    ephemeris: the TOA is where the phase model reads 0.5 + 0.02."""
    p = dict(PF.lookup("B0329+54"))
    dt, n, t0 = 1e-3, 3_600_000, 1790000000.0
    t = t0 + dt * (np.arange(n) + PF.ROW_CENTRE)
    ph, pm = PF.absolute_phase(t, p, 1413e6)
    tm = T.template(1024, dt, 32e6, 1413e6)
    late = 0.02
    pulse = np.interp(((ph - late) % 1.0) * 1024 - 0.5, np.arange(1024), tm, period=1024)
    rng = np.random.default_rng(5)
    power = (1.0 + 0.004 * pulse + 0.0056 * rng.standard_normal(n)).astype(np.float32)[:, None]
    path = str(tmp_path / "late_pulsar.h5")
    with h5py.File(path, "w") as hf:
        hf.create_dataset("frequency_hz", data=np.array([1413e6]))
        hf.create_dataset("power", data=power, chunks=(4096, 1))
        hf.create_dataset("time_marks", data=np.array([[0, t0]]))
        hf.attrs["dt_s"] = dt; hf.attrs["t0_unix"] = t0; hf.attrs["sample_rate_hz"] = 32e6
    toas = T.toas_for_recording(path, segments=2, tmpl=tm)
    assert len(toas) == 3 and toas[0]["pps"] == 0
    whole = toas[0]
    assert whole["tau"] == pytest.approx(late, abs=4 * whole["sigma_tau"])
    at, _ = PF.absolute_phase(np.array([whole["t_unix"] - 10, whole["t_unix"], whole["t_unix"] + 10]), p, 1413e6)
    assert (at[1] - 0.5 - whole["tau"] + 0.5) % 1.0 - 0.5 == pytest.approx(0.0, abs=1e-6)
    assert whole["err_us"] == pytest.approx(whole["sigma_tau"] * pm * 1e6, rel=1e-3)


def _synthetic_run(path, t0, minutes, late, seed, session=""):
    """B0329 at the absolute phase, `late` of a period behind the ephemeris."""
    p = dict(PF.lookup("B0329+54"))
    dt, n = 1e-3, int(minutes * 60_000)
    t = t0 + dt * (np.arange(n) + PF.ROW_CENTRE)
    ph, _ = PF.absolute_phase(t, p, 1413e6)
    tm = T.template(1024, dt, 32e6, 1413e6)
    pulse = np.interp(((ph - late) % 1.0) * 1024 - 0.5, np.arange(1024), tm, period=1024)
    rng = np.random.default_rng(seed)
    power = (1.0 + 0.004 * pulse + 0.0056 * rng.standard_normal(n)).astype(np.float32)[:, None]
    with h5py.File(path, "w") as hf:
        hf.create_dataset("frequency_hz", data=np.array([1413e6]))
        hf.create_dataset("power", data=power, chunks=(4096, 1))
        hf.create_dataset("time_marks", data=np.array([[0, t0]]))
        hf.attrs["dt_s"] = dt; hf.attrs["t0_unix"] = t0; hf.attrs["sample_rate_hz"] = 32e6
        if session:
            hf.attrs["pulsar_session"] = session
            hf.attrs["time_source"] = "pps"; hf.attrs["time_pps_verified"] = 1
    return tm


def test_a_session_in_pieces_is_one_toa_and_the_pieces_are_checks(tmp_path, monkeypatch):
    """A pulsar-monitor session interrupted by a booking: two 40-min pieces an
    hour apart, same session. Their folds add at the absolute phase into one
    session TOA, which recovers the offset with a smaller error than either
    piece; each piece's own TOA is named as a check and kept out of the .tim."""
    monkeypatch.setattr(T, "PROFILE_CACHE_DIR", str(tmp_path / "profiles"))
    late, t0 = 0.02, 1790000000.0
    runs = [(str(tmp_path / "20260928_200000_pulsar.h5"), t0, 11),
            (str(tmp_path / "20260928_214000_pulsar.h5"), t0 + 6000.0, 12)]
    per_run = []
    for path, start, seed in runs:
        tm = _synthetic_run(path, start, 40, late, seed, session="2026-09-28")
        analysis = PF.analyse_file(path, toa_bins=T.TOA_BINS)
        assert analysis[1].get("pulsar_session") == "2026-09-28"
        T.cache_profile(path, analysis[0]["toa"], analysis[1])
        per_run.append(T.timing_toas(path, analysis, segments=1))
    toas = per_run[-1]
    names = [t["name"] for t in toas]
    assert names == ["20260928_214000_pulsar.h5_p", "session_2026-09-28"]
    night = toas[-1]
    piece = toas[0]
    assert night["pieces"] == 2 and night["tobs_s"] == pytest.approx(4800, abs=5)
    assert night["pps"] == 1
    assert night["tau"] == pytest.approx(late, abs=4 * night["sigma_tau"])
    assert night["sigma_tau"] < 0.85 * piece["sigma_tau"]                  # ~1/sqrt(2)
    p = dict(PF.lookup("B0329+54"))
    at, _ = PF.absolute_phase(np.array([night["t_unix"] - 10, night["t_unix"], night["t_unix"] + 10]), p, 1413e6)
    assert (at[1] - 0.5 - night["tau"] + 0.5) % 1.0 - 0.5 == pytest.approx(0.0, abs=1e-6)
    tim = str(tmp_path / "b0329.tim")
    T.write_tim(per_run[0] + per_run[1], tim)
    assert _names(tim) == ["session_2026-09-28"]                          # rewritten, not duplicated
    assert _names(T.segment_file(tim)) == ["20260928_200000_pulsar.h5_p", "20260928_214000_pulsar.h5_p"]



def test_a_legacy_night_line_is_renamed_not_duplicated(tmp_path):
    """Session TOAs were named night_<session> until 2026-10-09. A .tim still
    holding one, written again with the same session's new name, must end
    with one line, renamed - two would count the session twice in a fit."""
    tim = str(tmp_path / "b0329.tim")
    old = ("night_2026-09-28T1942 1411.930000 61312.1130676850980 557.012 ar -pps 1 -snr 9.5 "
           "-tobs 57536 -bw 32.0 -be b200 -fe sawbird -tmpl epn_hx97b_1410")
    with open(tim, "w") as fh:
        fh.write("FORMAT 1\n" + old + "\n")
    T.write_tim([], tim)
    assert _names(tim) == ["session_2026-09-28T1942"]
    assert open(tim).read().split("\n")[1] == old.replace("night_", "session_", 1)
    new = {"name": "session_2026-09-28T1942", "freq_mhz": 1411.93, "mjd": "61312.1130676850980",
           "err_us": 500.0, "pps": 1, "snr": 10.0, "tobs_s": 57536, "bw_mhz": 32.0,
           "template": "epn_hx97b_1410"}
    with open(tim, "w") as fh:
        fh.write("FORMAT 1\n" + old + "\n")
    T.write_tim([new], tim)
    assert _names(tim) == ["session_2026-09-28T1942"]
    assert " 500.000 " in open(tim).read()


def test_mjd_text_keeps_the_nanoseconds():
    t = 1790467200.3005433
    s = T.mjd_string(t)
    from astropy.time import Time
    back = Time(int(s.split(".")[0]), float("0." + s.split(".")[1]), format="mjd", scale="utc").unix
    assert back == pytest.approx(t, abs=2e-7)                     # float64 unix's own resolution
    assert len(s.split(".")[1]) == 13


def _toa(name, mjd):
    return dict(name=name, mjd="%.13f" % mjd, err_us=300.0, freq_mhz=1413.0, snr=10.0,
                tobs_s=3600, bw_mhz=32.0, pps=0, template="t")


def _names(path):
    return [ln.split()[0] for ln in open(path) if ln.strip() and not ln.startswith(("FORMAT", "C "))]


def test_segments_are_kept_out_of_the_tim_a_fit_reads(tmp_path):
    """A segment is the same data as its night again, and a timing program
    fitting one file would count the night twice: the nights go in the .tim,
    the segments in a file of their own, and one written the old way - all
    in one file - is split on the next write."""
    tim = str(tmp_path / "b0329.tim")
    seg = T.segment_file(tim)
    assert seg == str(tmp_path / "b0329_segments.tim")
    with open(tim, "w") as fh:
        fh.write("FORMAT 1\n" + T.tim_line(_toa("a.h5_s0", 61309.9)) + "\n"
                 + T.tim_line(_toa("a.h5", 61310.1)) + "\n" + T.tim_line(_toa("a.h5_s1", 61310.2)) + "\n")
    T.write_tim([_toa("b.h5", 61311.1), _toa("b.h5_s0", 61310.9), _toa("a.h5", 61310.1)], tim)
    assert _names(tim) == ["a.h5", "b.h5"]
    assert _names(seg) == ["a.h5_s0", "a.h5_s1", "b.h5_s0"]                  # by time
    assert open(seg).readline() == "FORMAT 1\n"
    assert any(ln.startswith("C ") for ln in open(seg))


def test_a_segment_needs_more_snr_than_a_run():
    """A faint 4 h segment's best phase can be noise (the 10-19 run's last
    segment locked 0.61 of a period out at S/N 6.1), so segments are held to
    7; runs, pieces and sessions, never seen off-phase, keep 6."""
    toas = []
    for name in ("r.h5", "r.h5_p", "session_2026-10-19T1820", "r.h5_s0", "r.h5_s3"):
        for snr in (6.1, 7.2):
            t = _toa(name, 61333.0)
            t["snr"] = snr
            toas.append(t)
    kept = [(t["name"], t["snr"]) for t in T.writable(toas)]
    assert kept == [("r.h5", 6.1), ("r.h5", 7.2), ("r.h5_p", 6.1), ("r.h5_p", 7.2),
                    ("session_2026-10-19T1820", 6.1), ("session_2026-10-19T1820", 7.2),
                    ("r.h5_s0", 7.2), ("r.h5_s3", 7.2)]


def test_a_night_without_segments_makes_no_segment_file(tmp_path):
    tim = str(tmp_path / "b0329.tim")
    T.write_tim([_toa("a.h5", 61310.1)], tim)
    assert _names(tim) == ["a.h5"] and not os.path.exists(T.segment_file(tim))


@pytest.mark.skipif(not os.path.exists(PINT_PY), reason="no PINT environment")
def test_pint_agrees_with_our_phase_and_reads_our_tim(tmp_path):
    """PINT's arrivals at our site, from our par, sit at one fractional phase
    of absolute_phase (1 us over 5 h, 2026-09-27), and written back through
    our .tim writer they give PINT zero residuals."""
    par = T.write_par(str(tmp_path / "b.par"))
    mj = tmp_path / "mjds.json"
    json.dump([61310.0 + i / 24 for i in range(6)], open(mj, "w"))
    site = ["55.902426", "-4.307865", "50.0"]
    out = subprocess.run([PINT_PY, os.path.join(HERE, "pint_tools.py"), "fake", par, str(mj), "1413"] + site,
                         capture_output=True, text=True, timeout=600)
    t = np.array(json.loads(out.stdout.strip().splitlines()[-1])["t_unix"])
    p = dict(PF.B0329, phase_offset=0.0)
    fr = np.array([PF.absolute_phase(np.array([x - 30, x, x + 30]), p, 1413e6)[0][1] % 1.0 for x in t])
    spread_us = ((fr - fr[0] + 0.5) % 1.0 - 0.5) * 0.7145e6
    assert np.max(np.abs(spread_us)) < 5.0
    toas = [dict(name="f%d" % i, t_unix=x, mjd=T.mjd_string(x), err_us=1.0, freq_mhz=1413.0, snr=1,
                 tobs_s=0, bw_mhz=32, pps=1, template="t") for i, x in enumerate(t)]
    tim = T.write_tim(toas, str(tmp_path / "rt.tim"))
    out = subprocess.run([PINT_PY, os.path.join(HERE, "pint_tools.py"), "residuals", par, tim] + site,
                         capture_output=True, text=True, timeout=600)
    res = json.loads(out.stdout.strip().splitlines()[-1])
    assert np.max(np.abs(res["resid_us"])) < 0.5


@pytest.mark.skipif(not os.path.exists(PINT_PY), reason="no PINT environment")
def test_the_fit_reports_when_f0_is_free(tmp_path):
    """Three nights spanning a day free F0, and the result must still come
    back as JSON: PINT's uncertainties are longdouble, and the first real
    night that freed F0 (2026-09-29) crashed the fit with nothing on stdout."""
    par = T.write_par(str(tmp_path / "b.par"))
    mj = tmp_path / "mjds.json"
    json.dump([61310.1, 61311.1, 61312.1], open(mj, "w"))
    site = ["55.902426", "-4.307865", "50.0"]
    out = subprocess.run([PINT_PY, os.path.join(HERE, "pint_tools.py"), "fake", par, str(mj), "1413"] + site,
                         capture_output=True, text=True, timeout=600)
    t = json.loads(out.stdout.strip().splitlines()[-1])["t_unix"]
    toas = [dict(name="n%d.h5" % i, t_unix=x, mjd=T.mjd_string(x), err_us=500.0, freq_mhz=1413.0, snr=10,
                 tobs_s=3600, bw_mhz=32, pps=1, template="t") for i, x in enumerate(t)]
    tim = T.write_tim(toas, str(tmp_path / "b0329.tim"))
    fit = T.timing_fit(tim, par)
    assert "error" not in fit, fit
    assert fit["free"] == ["F0"] and fit["n_whole"] == 3
    c = T.PF.B0329                                   # the catalogue, carried to the data epoch
    f_then = c["f0"] + c["f1"] * (fit["pepoch"] - c["pepoch_mjd"]) * 86400.0
    assert 0 < fit["P_err"] < 1e-7 and abs(fit["P"] - 1 / f_then) < 5 * fit["P_err"]


def _stored_night(store, name, frac, weight, cal=None):
    """A profile store entry made directly: weighted sums S = C * frac."""
    extra = {} if cal is None else {"cal_t_sys_k": cal[0], "cal_effective_area_m2": cal[1]}
    np.savez(os.path.join(store, name + ".npz"), S=weight * frac, C=weight * np.ones_like(frac), hours=1.0,
             phase_offset=PF.B0329["phase_offset"], row_centre=PF.ROW_CENTRE, nbins=T.TOA_BINS, **extra)


def test_the_stack_puts_each_night_on_its_own_calibration(tmp_path, monkeypatch):
    """Two nights with the same fractional pulse, recorded at T_sys 200 and
    400 K, and a third with no calibration stored, which takes the one in
    force (300 K). Equal weights, so the stack in kelvin is 300 K times the
    fraction - each night converted before adding, not one T_sys for all."""
    store = tmp_path / "profiles"; store.mkdir()
    monkeypatch.setattr(T, "PROFILE_CACHE_DIR", str(store))
    monkeypatch.setattr(T, "OBS_DIR", str(tmp_path / "none"))
    monkeypatch.setattr(PF, "calibration_in_force",
                        lambda: {"cal_t_sys_k": 300.0, "cal_effective_area_m2": 7.0})
    frac = np.zeros(T.TOA_BINS); frac[T.TOA_BINS // 2] = 1e-4
    _stored_night(str(store), "a_pulsar", frac, 2.0, cal=(200.0, 7.0))
    _stored_night(str(store), "b_pulsar", frac, 2.0, cal=(400.0, 7.0))
    _stored_night(str(store), "c_pulsar", frac, 2.0)
    acc = T.accumulated_profile(fold_missing=False, calibrated=True)
    assert acc["t_sys_mean_k"] == pytest.approx(300.0)
    assert acc["kelvin"].max() == pytest.approx(300.0 * 1e-4)
    k_jy = 7.0 / (2 * PF.BOLTZMANN) * 1e-26
    assert acc["jansky"].max() == pytest.approx(300.0 * 1e-4 / k_jy)
    prof, hours, used = T.accumulated_profile(fold_missing=False)      # the plain form is unchanged
    assert len(used) == 3 and prof.max() == pytest.approx(1e-4)


def test_the_stack_takes_out_a_steady_drift_between_nights(tmp_path, monkeypatch):
    """Five nights over three weeks, each pulse 1.2% of a period later than
    the last (an ephemeris a little off, as by 2026-11): the stack lines them
    up at the first night's phase, so it is as narrow as one night; with only
    a few days of nights no line is trusted and nothing moves."""
    store = tmp_path / "profiles"; store.mkdir()
    monkeypatch.setattr(T, "PROFILE_CACHE_DIR", str(store))
    monkeypatch.setattr(T, "OBS_DIR", str(tmp_path / "none"))
    rng = np.random.default_rng(3)
    tm = T.template(T.TOA_BINS, PF.DT_S, 8e6, 1413e6)
    t0 = 1.79e9
    for k in range(5):
        frac = 1e-4 * T._rotated(tm, 0.012 * k) + rng.normal(0, 2e-6, T.TOA_BINS)
        np.savez(os.path.join(str(store), "n%d_pulsar.npz" % k), S=frac, C=np.ones(T.TOA_BINS), hours=10.0,
                 phase_offset=PF.B0329["phase_offset"], row_centre=PF.ROW_CENTRE, nbins=T.TOA_BINS,
                 t_first_unix=t0 + 5 * 86400.0 * k, t_last_unix=t0 + 5 * 86400.0 * k + 36000.0,
                 dt_s=PF.DT_S, bw_hz=8e6, freq_hz=1413e6)
    acc = T.accumulated_profile(fold_missing=False, calibrated=False)
    slope, t_ref, n = T.stack_drift([(t0 + 5 * 86400.0 * k + 18000.0, T._rotated(tm, 0.012 * k), tm, 10.0)
                                     for k in range(5)])
    assert n == 5 and slope == pytest.approx(0.012 / 5, rel=0.02)
    prof = acc[0]
    f = T.fit_shift(prof, tm)
    assert abs(f["tau"]) < 0.002                                  # at the first night's phase
    assert prof.max() == pytest.approx(1e-4, rel=0.03)            # not smeared
    # three nights a day apart: too short a span, so no alignment
    for k in range(3, 5):
        os.remove(os.path.join(str(store), "n%d_pulsar.npz" % k))
    for k in range(3):
        np.savez(os.path.join(str(store), "n%d_pulsar.npz" % k), S=1e-4 * T._rotated(tm, 0.012 * k),
                 C=np.ones(T.TOA_BINS), hours=10.0, phase_offset=PF.B0329["phase_offset"],
                 row_centre=PF.ROW_CENTRE, nbins=T.TOA_BINS,
                 t_first_unix=t0 + 86400.0 * k, t_last_unix=t0 + 86400.0 * k + 36000.0)
    assert T.accumulated_profile(fold_missing=False, calibrated=True)["drift"] is None


def test_the_stack_is_lined_up_on_the_timing_fit_and_each_residual(tmp_path, monkeypatch):
    """Nights folded on an ephemeris 2e-9 off in F0, each also off by its own
    residual: given the fit's F0, F1 and residuals the stack puts every night
    with a TOA at the first night's model phase. A night with no TOA in the
    fit is moved by the model alone."""
    store = tmp_path / "profiles"; store.mkdir()
    monkeypatch.setattr(T, "PROFILE_CACHE_DIR", str(store))
    monkeypatch.setattr(T, "OBS_DIR", str(tmp_path / "none"))
    c = PF.B0329
    pep = 61330.0
    dtc = (pep - c["pepoch_mjd"]) * 86400.0
    f0c = c["f0"] + c["f1"] * dtc + 0.5 * c["f2"] * dtc ** 2
    f1c = c["f1"] + c["f2"] * dtc
    f0p = f0c - 2.8e-9
    mjds = [61310.0 + 5 * k for k in range(5)]
    resid_us = [300.0, -500.0, 0.0, 800.0, -200.0]
    tm = T.template(T.TOA_BINS, PF.DT_S, 8e6, 1413e6)
    for k, m in enumerate(mjds):
        tau = 2.8e-9 * (m - pep) * 86400.0 + resid_us[k] * 1e-6 * f0p
        t_unix = (m - 40587.0) * 86400.0
        np.savez(os.path.join(str(store), "n%d_pulsar.npz" % k), S=1e-4 * T._rotated(tm, tau),
                 C=np.ones(T.TOA_BINS), hours=10.0, phase_offset=c["phase_offset"],
                 row_centre=PF.ROW_CENTRE, nbins=T.TOA_BINS, recording="n%d_pulsar.h5" % k, session="",
                 t_first_unix=t_unix - 18000.0, t_last_unix=t_unix + 18000.0)
    fit = {"F0": f0p, "F1": f1c, "pepoch": pep, "mjd": mjds[:4],
           "names": ["n%d_pulsar.h5" % k for k in range(4)], "resid_us": resid_us[:4], "whole": [True] * 4}
    al = T.timing_alignment(fit)
    first = 2.8e-9 * (mjds[0] - pep) * 86400.0
    for k, m in enumerate(mjds):
        d = np.load(os.path.join(str(store), "n%d_pulsar.npz" % k))
        moved = T._rotated(d["S"], al("n%d_pulsar.h5" % k, m))
        want = first + (resid_us[4] * 1e-6 * f0p if k == 4 else 0.0)      # the last has no TOA
        assert T.fit_shift(moved, tm)["tau"] == pytest.approx(want, abs=2e-4)
    acc = T.accumulated_profile(fold_missing=False, calibrated=True, timing=fit)
    assert acc["aligned"]["method"] == "timing" and acc["aligned"]["n_resid"] == 4
    assert T.timing_alignment({"error": "no PINT environment"}) is None


def test_a_recording_is_scaled_by_its_own_calibration_not_todays(monkeypatch):
    monkeypatch.setattr(PF, "calibration_in_force",
                        lambda: {"cal_t_sys_k": 187.0, "cal_effective_area_m2": 7.0})
    t, k, where = PF.radiometer_scale({"cal_t_sys_k": 349.0, "cal_effective_area_m2": 6.2})
    assert (t, where) == (349.0, "recorded") and k == pytest.approx(6.2 / (2 * PF.BOLTZMANN) * 1e-26)
    t, k, where = PF.radiometer_scale({})
    assert (t, where) == (187.0, "current")
    monkeypatch.setattr(PF, "calibration_in_force", lambda: {})
    assert PF.radiometer_scale({}) == (None, None, "")


def test_the_mean_flux_is_the_pulse_area_over_the_period():
    """A boxcar 10 ms wide of fractional height h in a 0.714 s period: the
    period-averaged fraction is h * 10 ms / P, times T_sys over K/Jy."""
    nb, P, h = 1024, 0.714, 1e-3
    ph = (np.arange(nb) + 0.5) / nb
    p = np.where(np.abs(ph - 0.5) < 0.005 / P, h, 0.0)
    s, e = PF.mean_flux_mjy(p, P, 200.0, 2.5e-3)
    area = p.sum() / nb
    assert s == pytest.approx(area * 200.0 / 2.5e-3 * 1e3)
    assert s == pytest.approx(h * 0.010 / P * 200.0 / 2.5e-3 * 1e3, rel=0.05)
    assert e == 0.0                                            # a noiseless off-pulse region


def test_a_toa_is_labelled_with_the_frequency_its_pulse_arrived_at():
    """The summed 32 MHz band peaks when the pulse reaches its gain- and
    spectrum-weighted frequency, 1411.93 MHz, 84 us after 1413.000: that is
    the frequency the stamped time belongs to. An unmeasured band keeps its
    centre."""
    assert T.toa_freq_mhz(1412999999.999998, 32e6) == 1411.93
    assert T.toa_freq_mhz(1420.0e6, 8e6) == 1420.0
    assert T.toa_freq_mhz(1413.0e6, None) == 1413.0
    k = PF.K_DM_S * PF.B0329["dm"]
    assert 80e-6 < k * (1 / 1411.93 ** 2 - 1 / 1413.0 ** 2) < 90e-6


def _scintillating_run(amps, noise, seed=0):
    """60 s pieces of a 1024-bin fold: the template at phase 0.5 scaled by
    each piece's amplitude, plus white noise; C equal throughout."""
    rng = np.random.default_rng(seed)
    tm = T.template(T.TOA_BINS, PF.DT_S, 32e6, 1413e6)
    P = np.asarray(amps)[:, None] * tm[None, :] + rng.normal(0, noise, (len(amps), T.TOA_BINS))
    C = np.full_like(P, 50.0)
    return P * C, C, tm


def _snr(S, C, tm, f=None):
    s, c = T.weighted_sums(S, C, np.ones(len(S)) if f is None else f)
    return T.fit_shift(s / c, tm)["snr"]


def test_the_neighbour_mean_leaves_the_piece_itself_out():
    x = np.array([1.0, 2.0, 100.0, 4.0, 5.0]); ok = np.ones(5, bool)
    est, cnt = T._neighbour_means(x, ok, 1)
    assert est[2] == pytest.approx(3.0) and cnt[2] == 2           # (2 + 4) / 2: its own 100 is not in it
    assert est[0] == pytest.approx(2.0) and cnt[0] == 1
    ok[3] = False                                                  # an empty piece counts for nothing
    est, cnt = T._neighbour_means(x, ok, 1)
    assert est[2] == pytest.approx(2.0) and cnt[2] == 1


def test_scintillation_weights_follow_a_scintillating_pulsar_and_gain():
    """A pulse that is bright for an hour in eighteen: the weights rise
    through the bright hour, and the weighted fold beats the equal one, on
    average over noise realisations."""
    n = 1080
    t = np.arange(n)
    amps = 0.3 + 3.0 * np.exp(-0.5 * ((t - 600) / 15.0) ** 2)   # a 35-min scintle
    gains = []
    for seed in range(6):
        S, C, tm = _scintillating_run(amps, 2.0, seed)
        f, info = T.scintillation_weights(S, C, tm)
        assert info["applied"]
        gains.append(_snr(S, C, tm, f) / _snr(S, C, tm))
    assert np.mean(gains) > 1.3
    assert f[600] > 3 * np.median(f) and f.mean() == pytest.approx(1.0, abs=0.15)


def test_a_steady_pulsar_keeps_near_equal_weights():
    S, C, tm = _scintillating_run(np.full(600, 0.5), 2.0, seed=4)
    f, info = T.scintillation_weights(S, C, tm)
    assert info["applied"] and np.std(f) < 0.25
    assert _snr(S, C, tm, f) > 0.95 * _snr(S, C, tm)


def test_no_detection_means_equal_weights():
    S, C, tm = _scintillating_run(np.zeros(600), 2.0, seed=5)
    f, info = T.scintillation_weights(S, C, tm)
    assert not info["applied"] and "below" in info["reason"] and np.all(f == 1.0)


def test_the_tim_line_says_whether_the_toa_was_weighted():
    t = {"name": "x", "freq_mhz": 1411.93, "mjd": "61380.5", "err_us": 200.0, "pps": 1, "snr": 30.0,
         "tobs_s": 64000, "bw_mhz": 32.0, "template": T.TEMPLATE_NAME, "scint_weighted": 1}
    assert T.tim_line(t).endswith("-sw 1")
    del t["scint_weighted"]
    assert T.tim_line(t).endswith("-sw 0")


def _halves(night_amps, noise, seed=0, extra_even=None):
    """Even/odd halves of several nights' folds: the template at 0.5 scaled
    by each night's brightness, white noise; `extra_even` adds a pulse-shaped
    excess to one night's even half only, as noise that mimics the pulse."""
    rng = np.random.default_rng(seed)
    tm = T.template(T.TOA_BINS, PF.DT_S, 32e6, 1413e6)
    a = np.repeat(np.asarray(night_amps, float)[:, None], 2, axis=1)
    P = a[:, :, None] * tm[None, None, :] + rng.normal(0, noise, (len(night_amps), 2, T.TOA_BINS))
    if extra_even is not None:
        n, x = extra_even
        P[n, 0] += x * tm
    C = np.full_like(P, 100.0)
    return P * C, C, tm


def test_each_half_of_a_night_is_weighted_by_the_other_half():
    """A pulse-shaped excess in one night's even half (noise that looks like
    the pulse) raises the weight of its ODD half, never of the even half it
    sits in - so it is never multiplied by a weight that followed it."""
    amps = [1.0] * 12
    S, C, tm = _halves(amps, 1.0, seed=1)
    g0, info = T.night_weights(S, C, tm)
    assert info["applied"]
    S, C, tm = _halves(amps, 1.0, seed=1, extra_even=(3, 4.0))
    g1, _ = T.night_weights(S, C, tm)
    assert g1[3, 1] > 1.5 * g0[3, 1]                  # the odd half follows the even half's brightness
    assert g1[3, 0] / g1[np.arange(12) != 3, 0].mean() == pytest.approx(
        g0[3, 0] / g0[np.arange(12) != 3, 0].mean(), rel=0.25)   # the even half is not weighted up by itself


def test_bright_nights_count_for_more_and_the_stack_gains():
    amps = np.array([0.2, 0.3, 3.0, 0.4, 0.2, 2.5, 0.3, 0.25, 0.35, 2.0])
    gains = []
    for seed in range(6):
        S, C, tm = _halves(amps, 0.8, seed=seed)
        g, info = T.night_weights(S, C, tm)
        sw = (g[:, :, None] * S).sum(axis=(0, 1)); cw = (g[:, :, None] * C).sum(axis=(0, 1))
        se = S.sum(axis=(0, 1)); ce = C.sum(axis=(0, 1))
        gains.append(T.fit_shift(sw / cw, tm)["snr"] / T.fit_shift(se / ce, tm)["snr"])
    assert np.mean(gains) > 1.2
    assert g[2].mean() > 3 * g[0].mean()


def test_no_pulsar_in_the_stack_means_equal_night_weights():
    S, C, tm = _halves(np.zeros(8), 1.0, seed=2)
    g, info = T.night_weights(S, C, tm)
    assert not info["applied"] and np.all(g == 1.0)


def _synthetic_analysis(amps, noise, junk=None, seed=0):
    """An analyse_file result for toas_for_recording: 60 s pieces of the
    1024-bin fold with the template at 0.5 scaled by `amps`, white noise,
    and optionally `junk` = (first, last, amplitude, phase shift): a
    pulse-shaped signal at the wrong phase over those pieces, as persistent
    interference that the neighbours see too."""
    rng = np.random.default_rng(seed)
    tm = T.template(T.TOA_BINS, PF.DT_S, 32e6, 1413e6)
    n = len(amps)
    P = np.asarray(amps, float)[:, None] * tm[None, :] + rng.normal(0, noise, (n, T.TOA_BINS))
    if junk is not None:
        i0, i1, a, d = junk
        P[i0:i1] += a * T._rotated(tm, d)
    C = np.full_like(P, 50.0)
    t0, per = 1.79e9, 0.7145
    knots = t0 + 60.0 * np.arange(n + 2)
    toa = {"S": P * C, "C": C, "sub_t0": t0 + 60.0 * np.arange(n), "t_first": t0, "t_last": t0 + 60.0 * n,
           "sub_s": 60.0, "knots": knots, "phi_k": (knots - t0) / per, "p_mean": per,
           "freq_hz": 1413e6, "bw_hz": 32e6, "dt_s": PF.DT_S}
    return {"toa": toa}, {"time_source": "pps", "time_pps_verified": 1}


def test_weights_that_follow_interference_neither_create_nor_move_a_toa():
    """A faint pulsar, and 25 minutes of a strong pulse-shaped signal 0.012
    of a period early in the last segment (the 2026-10-04 case): the
    weights pile onto it, so the weighted segment reads well above the
    equal one. It must not be written on that S/N, and where it is written
    its phase must not have been moved by the weights."""
    n = 960
    amps = np.full(n, 0.25)
    r, attrs = _synthetic_analysis(amps, 2.0, junk=(900, 925, 3.0, -0.012), seed=3)
    toas = T.toas_for_recording("x_pulsar.h5", segments=4, analysis=(r, attrs))
    seg3 = [t for t in toas if t["name"].endswith("_s3")][0]
    whole = [t for t in toas if t["name"] == "x_pulsar.h5"][0]
    for t in (seg3, whole):
        if t["scint_weighted"]:
            assert abs(t["tau"]) < 0.006, t                      # not dragged to the junk's phase
        else:
            assert t["unweighted_because"]
    kept = T.writable(toas)
    for t in kept:
        assert t["snr_equal"] >= T.min_snr(t["name"])


def test_choose_fit_keeps_the_weighted_fit_when_it_agrees():
    """Same-data error sqrt(0.0010^2 - 0.0008^2) = 0.0006: a 0.0006 move is
    one sigma and kept; 0.0020 is 3.3 sigma and rejected, though it is only
    1.6 sigma on the two errors in quadrature - the 30-31 Oct case."""
    fit_w = {"tau": 0.0010, "sigma_tau": 0.0008, "snr": 20}
    fit_e = {"tau": 0.0004, "sigma_tau": 0.0010, "snr": 16}
    assert T._choose_fit(fit_w, fit_e)[1] is True
    fit_w["tau"] = 0.0024
    f, used, why = T._choose_fit(fit_w, fit_e)
    assert used is False and f is fit_e and "same-data" in why
    # a weighting that gains nothing: the floor, 0.3 sigma_equal, sets the scale
    fit_w = {"tau": 0.0008, "sigma_tau": 0.0010, "snr": 16}
    assert T._choose_fit(fit_w, fit_e)[1] is True                 # 0.0004 / 0.0003 = 1.3 sigma
    fit_w["tau"] = 0.0016
    assert T._choose_fit(fit_w, fit_e)[1] is False                # 4 sigma


def test_the_60s_pieces_are_stored_and_backfilled_until_the_deadline(tmp_path, monkeypatch):
    """A recording's pieces are kept at 256 bins; the backfill stores those
    missing, skips a short recording, leaves current ones alone, and starts
    nothing after its deadline."""
    import time as _time
    import h5py
    obs = tmp_path / "obs"; obs.mkdir()
    monkeypatch.setattr(T, "SUBPROFILE_DIR", str(tmp_path / "sub"))
    recs = []
    for name, rows in (("20261201_140000_pulsar.h5", 700), ("20261202_140000_pulsar.h5", 5),
                       ("20261203_140000_pulsar.h5", 700)):
        p = obs / name
        with h5py.File(p, "w") as hf:
            hf.create_dataset("power", data=np.zeros((rows, 1), np.float32))
            hf.attrs["dt_s"] = 1.0                       # 700 rows of 1 s: 11.7 min; 5 rows: too short
        recs.append(str(p))
    r, attrs = _synthetic_analysis(np.full(20, 1.0), 1.0, seed=1)
    folded = []

    def fold(path):
        folded.append(os.path.basename(path))
        return r, attrs
    lines = list(T.backfill_subprofiles(_time.time() + 600, obs_dir=str(obs), fold=fold))
    assert folded == ["20261201_140000_pulsar.h5", "20261203_140000_pulsar.h5"]
    assert all(ln.startswith("stored") for ln in lines) and len(lines) == 2
    d = np.load(T._subprofile_path(recs[0]))
    assert d["S"].shape == (20, T.SUBPROFILE_BINS) and d["S"].dtype == np.float32 and len(d["f"]) == 20
    assert T.subprofiles_current(recs[0]) and not T.subprofiles_current(recs[1])
    folded.clear()
    assert list(T.backfill_subprofiles(_time.time() + 600, obs_dir=str(obs), fold=fold)) == []
    os.utime(recs[2], (_time.time() + 5, _time.time() + 5))      # the recording changed since
    lines = list(T.backfill_subprofiles(_time.time() - 1, obs_dir=str(obs), fold=fold))
    assert folded == [] and lines and lines[0].startswith("stopped before 20261203")


def test_a_polarised_feed_is_timed_without_an_hour_angle_bias(tmp_path, monkeypatch):
    """Pieces recorded through a linear feed whose view of the profile turns
    with parallactic angle (here 16 h through transit): fitted with Stokes
    I alone, the 4 h segments' phases follow the angle; with the feed's
    response the template follows it too and every segment sits at zero."""
    import json as _json
    feed = {"v": 0.0, "x": 0.0, "y": 0.9, "sense": 1, "use_for_timing": True}
    fp = tmp_path / "feed.json"
    fp.write_text(_json.dumps(feed))
    n = 960
    t0 = 1796566338.0                                     # 2026-12-06 14:12 UTC, a real night's start
    t_mid = t0 + 60.0 * np.arange(n) + 30.0
    q = np.radians(T.parallactic_angle_deg(t_mid))
    rng = np.random.default_rng(2)
    rows = [T.pol_template((np.cos(2 * a), np.sin(2 * a), 1.0), T.TOA_BINS, PF.DT_S, 32e6, 1413e6, feed)
            for a in q]
    P = 1e-4 * np.array(rows) + rng.normal(0, 3e-7, (n, T.TOA_BINS))
    C = np.full_like(P, 50.0)
    knots = t0 + 60.0 * np.arange(n + 2)
    toa = {"S": P * C, "C": C, "sub_t0": t0 + 60.0 * np.arange(n), "t_first": t0, "t_last": t0 + 60.0 * n,
           "sub_s": 60.0, "knots": knots, "phi_k": (knots - t0) / 0.7145, "p_mean": 0.7145,
           "freq_hz": 1413e6, "bw_hz": 32e6, "dt_s": PF.DT_S}
    analysis = ({"toa": toa}, {"time_source": "pps", "time_pps_verified": 1})
    plain = T.toas_for_recording("x_pulsar.h5", segments=4, analysis=analysis)   # no feed model: Stokes I
    monkeypatch.setattr(T, "FEED_POL_FILE", str(fp))
    pol = T.toas_for_recording("x_pulsar.h5", segments=4, analysis=analysis)
    seg = lambda ts: np.array([t["tau"] for t in ts if "_s" in t["name"]])
    assert all(t["template"].endswith("_pol") for t in pol) and not any(t["template"].endswith("_pol") for t in plain)
    assert np.max(np.abs(seg(pol))) < 2e-4                       # the polarised template removes it
    assert np.ptp(seg(plain)) > 5 * np.ptp(seg(pol))             # Stokes I follows the angle


def test_a_feed_model_marked_not_for_timing_leaves_stokes_i(tmp_path, monkeypatch):
    import json as _json
    fp = tmp_path / "feed.json"
    fp.write_text(_json.dumps({"v": 0.1, "x": -0.2, "y": 0.7, "sense": 1, "use_for_timing": False}))
    monkeypatch.setattr(T, "FEED_POL_FILE", str(fp))
    assert T.feed_polarisation() is None
    assert T.feed_polarisation(for_timing=False)["y"] == 0.7
