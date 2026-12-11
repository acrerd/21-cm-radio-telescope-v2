#!/usr/bin/env python3
"""Pulsars on a 3 m dish: a folded detection from a fast total-power recording.

A pulsar's mean flux is far below what one pulse can show here - B0329+54 at
203 mJy is 0.48 mK mean against 0.4 K of noise per pulse - so it is only ever
a **folded** detection: the band power sampled every millisecond for an hour,
added up at the pulsar's period, so the pulse stands at its peak of ~50 mK
while the noise averages down as the square root of the number of periods.
At T_sys 190 K that is 5 sigma in ~75 minutes; at 100 K, ~20.

The recording (`b210_h1_receiver.py --headless` with H1_MODE=pulsar) is a
small filterbank rather than a single number: `NCHAN` channels across the
8 MHz at `DT_S`, ~230 MB an hour. The channels are for **interference**: a
channel hit by a carrier or a burst can be dropped, or masked in time and
frequency by PRESTO's rfifind, where a single band sum could not be cleaned.
They also let each channel's gain drift and the SAW tilt divide out on their
own before the sum, though a detrended band sum would do nearly as well.
They are **not** for dispersion: the sweep across our band is 0.6 ms at DM
26.76, under one 1 ms sample, so dedispersing gains 0.1% of S/N and the
sweep cannot be seen at this S/N (the per-channel panel's DM line is
effectively vertical; it is an interference view, not a proof of the pulsar).

The period used is the catalogue's barycentric period brought to the
telescope: the observer's velocity toward the pulsar - Earth's rotation and
orbit, astropy's barycentric correction - compresses or stretches the pulse
train by up to a part in 10^4, which over an hour of 5000 periods is most of
a period. Integrated across the run rather than held fixed, since the
rotation term changes through the hour. The fold used to search a small
window of fractional period around the prediction as a check on that
conversion; it landed within 0.2 ppm on the first strong nights and was
removed on 2026-10-20, when the TOAs and PINT residuals had long since become
the far finer check, and on weak nights the search only found noise.

Absolute time is not needed for any of this. The fold wants the sample
cadence stable (the B200's clock, on the external reference) and the start
time to a millisecond (the host clock); pulsar *timing* would want a PPS, and
this is not that.

Built for B0329+54 alone: at 203 mJy and a 1% duty cycle it needs an hour
here, and the next brightest (B0950+08) twenty times as long. The par block
is hard-wired; there is no catalogue.
"""
import json
import math
import os

import numpy as np

C_M_S = 299792458.0

NCHAN = 1               # the whole band summed (2026-09-26; 16 bought nothing on the sky, at 16x the storage)
DT_S = 1.0e-3           # one row per millisecond
NBINS = 64              # phase bins in the folded profile
SUBINT_S = 600.0        # sub-integration length for the time-phase panel (10 min, 2026-09-27)
DETREND_S = 10.0        # running-median window for each channel's gain drift

# The one pulsar this dish can fold in an evening, as a par block. Everything
# else is a factor of 20 or more in time at any T_sys we will reach (B0950+08
# at 8 h is the nearest), so the mode is built for B0329+54 and nothing
# else: no catalogue, no picker, no lookup. Values as published in the ATNF
# catalogue (PSR J0332+5434) as remembered here; the PINT fit of the TOAs
# refines F0 and F1, and the number that matters most - the barycentric
# period - is good to nine digits.
#
#   PSRJ   J0332+5434      PSRB  B0329+54
#   RAJ    03:32:59.4096   DECJ  +54:34:43.329      (J2000)
#   F0     1.399538 Hz     P0    0.714519699726 s
#   P1     2.0496e-15      PEPOCH 46473 (MJD)
#   DM     26.7641         S1400 203 mJy   W50 ~6.6 ms
PULSAR_NAME = "B0329+54"
B0329 = {
    "name": PULSAR_NAME, "psrj": "J0332+5434",
    "ra_deg": 15.0 * (3 + 32 / 60.0 + 59.4096 / 3600.0),
    "dec_deg": 54 + 34 / 60.0 + 43.329 / 3600.0,
    "period_s": 0.714519699726, "pdot": 2.04826e-15, "pepoch_mjd": 46473.0,   # ATNF F0/F1 (hlk+04), checked 2026-09-26
    "dm": 26.7641, "s1400_mjy": 203.0, "w50_ms": 6.6,
    # The spin ephemeris as ATNF gives it (PEPOCH in TDB), for absolute phase,
    # and the position's epoch and proper motion (0.3 arcsec since POSEPOCH is
    # 0.7 ms of annual Roemer error - small, but free to remove).
    "f0": 1.399541538720, "f1": -4.011970e-15, "f2": 5.3e-28,
    "posepoch_mjd": 56000.0, "pmra_mas_yr": 16.97, "pmdec_mas_yr": -10.37,
    # Phase zero, chosen once (2026-09-27) so the pulse of the first
    # detection, 20260926_203116_pulsar.h5, folds to 0.5: with no offset its
    # matched peak fell at 0.1895. Every other run lands at 0.5 by
    # prediction, so where one actually lands is a check on the ephemeris,
    # the barycentring and the clock together. Change it only with a reason
    # that applies to every run, never to centre one night.
    "phase_offset": 0.3105,
    "note": "circumpolar from Glasgow; scintillates by factors of two or three over an hour",
}


def lookup(name=None):
    """B0329+54 under any of its names (or with no name at all), else None."""
    key = str(name or PULSAR_NAME).strip().upper().replace(" ", "")
    if key in ("B0329+54", "0329+54", "J0332+5434", "0332+5434", "PSRB0329+54", "PSRJ0332+5434"):
        return dict(B0329)
    return None


def period_at(unix_time):
    """The barycentric period at a date, P0 + P1 x (t - PEPOCH): 2.6 us
    beyond the epoch by 2026, four parts in 10^6, a fifth of a period across
    an hour of 5000 - small, but free to include."""
    mjd = float(unix_time) / 86400.0 + 40587.0
    return B0329["period_s"] + B0329["pdot"] * (mjd - B0329["pepoch_mjd"]) * 86400.0


# ---------------------------------------------------------------------------
# the period at the telescope


def _site_location():
    import observatory
    from astropy import units as u
    from astropy.coordinates import EarthLocation
    return EarthLocation(lat=observatory.SITE_LAT_DEG * u.deg, lon=observatory.SITE_LON_DEG * u.deg,
                         height=observatory.SITE_HEIGHT_M * u.m)


def observer_velocity_toward(ra_deg, dec_deg, t_unix):
    """The observer's velocity toward the pulsar, m/s, at each `t_unix`
    (scalar or array): astropy's barycentric radial-velocity correction,
    which is the number to add to an observed radial velocity to make it
    barycentric - positive when the site is moving toward the source."""
    from astropy import units as u
    from astropy.coordinates import SkyCoord
    from astropy.time import Time
    tgt = SkyCoord(ra=ra_deg * u.deg, dec=dec_deg * u.deg, frame="icrs")
    times = Time(np.atleast_1d(np.asarray(t_unix, float)), format="unix")
    rv = tgt.radial_velocity_correction("barycentric", obstime=times, location=_site_location())
    return np.asarray(rv.to_value(u.m / u.s), float)


def topocentric_period(period_bary_s, ra_deg, dec_deg, t_unix):
    """The apparent period at the site: an observer moving toward the pulsar
    at v sees the pulses arrive faster, P_topo = P_bary (1 - v/c)."""
    v = observer_velocity_toward(ra_deg, dec_deg, t_unix)
    return period_bary_s * (1.0 - v / C_M_S)


K_DM_S = 4.148808e3      # dispersion constant, s MHz^2 pc^-1 cm^3


def absolute_phase(t_unix, pulsar=None, freq_hz=None, knot_s=60.0):
    """Pulse phase from the pulsar's own ephemeris, the same zero every run.

    Each time goes to the solar-system barycentre - TDB, plus astropy's
    light-travel time from the site (the Roemer delay, up to 500 s over the
    year) toward the pulsar's position at that date (proper motion applied)
    - less the dispersion delay at `freq_hz`, and the phase is the ATNF spin
    ephemeris there: F0 dt + F1 dt^2/2 + F2 dt^3/6 from PEPOCH, plus the
    fixed `phase_offset` that puts the pulse at 0.5. `phase_track` counted
    from each file's first sample, so each run had its own zero; this is
    TEMPO's TZR idea. Evaluated on `knot_s` knots and interpolated (the
    curvature between knots is 1e-7 of a period). Returns (phase, mean
    topocentric period) like `phase_track`. Precision: dt is 1.3e9 s, so
    float64 phase is good to ~3e-7 of a period.
    """
    from astropy import units as u
    from astropy.coordinates import SkyCoord
    from astropy.time import Time
    p = pulsar or B0329
    t = np.asarray(t_unix, float)
    lo, hi = float(np.min(t)), float(np.max(t))
    knots = np.arange(lo, hi + knot_s, knot_s) if hi > lo else np.array([lo, lo + 1.0])
    tk = Time(knots, format="unix", scale="utc", location=_site_location())
    yrs = (tk.mjd - p.get("posepoch_mjd", tk.mjd[0])) / 365.25
    dec = p["dec_deg"] + p.get("pmdec_mas_yr", 0.0) * yrs / 3.6e6
    ra = p["ra_deg"] + p.get("pmra_mas_yr", 0.0) * yrs / 3.6e6 / np.cos(np.radians(p["dec_deg"]))
    coord = SkyCoord(ra=ra * u.deg, dec=dec * u.deg, frame="icrs")
    tb = tk.tdb + tk.light_travel_time(coord, "barycentric")
    dt = (tb - Time(p["pepoch_mjd"], format="mjd", scale="tdb")).to_value(u.s)
    if freq_hz:
        dt = dt - K_DM_S * p.get("dm", 0.0) / (float(freq_hz) / 1e6) ** 2
    f0, f1, f2 = p["f0"], p.get("f1", 0.0), p.get("f2", 0.0)
    whole = np.floor(f0 * dt)                     # keep the numbers small before adding the offset
    phk = (f0 * dt - whole) + 0.5 * f1 * dt ** 2 + f2 * dt ** 3 / 6.0 + p.get("phase_offset", 0.0)
    phk = phk + (whole - whole[0])                # continuous across the run
    # Whole periods only, so the fraction - the phase that matters - is kept:
    # counted from the run's first period, as n_periods assumes (the F1 term
    # alone is -3300 periods by now).
    phk = phk - np.floor(phk[0])
    freq_topo = np.gradient(phk, knots) if len(knots) > 2 else np.array([f0, f0])
    return np.interp(t, knots, phk), float(1.0 / np.mean(freq_topo))


def phase_track(t_unix, period_bary_s, ra_deg, dec_deg, knot_s=60.0):
    """Pulse phase (in periods, from the first sample) at each time, with
    the topocentric period integrated across the run rather than held at
    its value at the start: the rotation term alone changes the period by
    a few parts in 10^7 over an hour, a fifth of a period by the end."""
    t = np.asarray(t_unix, float)
    knots = np.arange(t[0], t[-1] + knot_s, knot_s)
    if len(knots) < 2:
        knots = np.array([t[0], t[-1] + 1.0])
    p_knots = topocentric_period(period_bary_s, ra_deg, dec_deg, knots)
    f_knots = 1.0 / p_knots
    # cumulative phase at the knots, then interpolated (f is smooth)
    dphi = np.diff(knots) * 0.5 * (f_knots[:-1] + f_knots[1:])
    phi_knots = np.concatenate([[0.0], np.cumsum(dphi)])
    return np.interp(t, knots, phi_knots), float(np.mean(p_knots))


# ---------------------------------------------------------------------------
# the recording


ROW_CENTRE = 0.5        # a row's time is its middle: mark + (i + 0.5) dt (2026-09-27, #48)


def row_times(n_rows, dt_s, t0_unix, time_marks=None):
    """The time of each row's MIDDLE. With the radio's `time_marks` - (row,
    device time of that row's first sample) at the start and after every
    overflow - each stretch between marks is timed from its own mark and the
    row count, so a dropped block moves the rows after it by exactly what was
    dropped rather than not at all. Without marks (a demo recording, an old
    file) the rows start at t0 + i dt. Mid-row, not start: a row is the sum
    of dt of samples, so its centroid is half a row after its first sample,
    and a TOA stamped at the start would be 0.5 ms early (constant, but
    wrong)."""
    i = np.arange(n_rows, dtype=float) + ROW_CENTRE
    marks = np.asarray(time_marks, float).reshape(-1, 2) if time_marks is not None else np.empty((0, 2))
    marks = marks[np.argsort(marks[:, 0])] if len(marks) else marks
    if not len(marks):
        return t0_unix + dt_s * i
    t = np.empty(n_rows)
    # A mark's row may be fractional (the exact sample of an overflow's first
    # sample over the samples per row, _TagTap): the arithmetic keeps the
    # fraction, and a stretch starts at the first row wholly after its mark -
    # the row the gap falls in began before it, on the previous mark.
    r = marks[:, 0]
    starts = np.ceil(r - 1e-9).astype(int)
    for k, (rk, tm) in enumerate(zip(r, marks[:, 1])):
        lo = 0 if k == 0 else min(max(starts[k], 0), n_rows)
        hi = min(starts[k + 1], n_rows) if k + 1 < len(r) else n_rows
        t[lo:hi] = tm + dt_s * (i[lo:hi] - rk)
    return t


def pps_second_error_s(attrs):
    """Whole seconds the radio's clock was set wrong by at the start, or 0.

    A PPS-timed recording whose start check failed with the radio a whole
    number of seconds from the host (to 0.05 s) has the right sub-second -
    the PPS latched it - and the wrong second: the receiver named the edge
    from floor(host), and a host a fraction of a millisecond behind the PPS
    named the second before (2026-11-02: radio - host -0.9995 s, the fold
    0.40 of a period off; set_device_time rounds since 11-04). The host
    names the second to its NTP error, a few ms, so the integer is certain.
    Anything else - a check that failed by a fraction of a second, a host-
    timed file - is not corrected."""
    if str(attrs.get("time_source", "")) != "pps" or int(attrs.get("time_pps_verified", 1)):
        return 0.0
    d = attrs.get("time_device_minus_host_s")
    if d is None:
        return 0.0
    k = round(float(d))
    return float(k) if k != 0 and abs(float(d) - k) < 0.05 else 0.0


def pps_timed(attrs):
    """Whether a recording's times are PPS times: verified at the start, or
    off by a whole second that pps_second_error_s takes out."""
    return int(str(attrs.get("time_source", "host")) == "pps"
               and (int(attrs.get("time_pps_verified", 0)) == 1 or pps_second_error_s(attrs) != 0))


def read_time_marks(hf, attrs):
    """The file's (row, device time) marks, sorted, with any whole-second
    error of the radio's clock taken out (pps_second_error_s). Every reader
    of the marks goes through this, so a fold, its TOA, prepfold's -phs and
    the .fil export cannot disagree about when a row was."""
    marks = np.asarray(hf["time_marks"][:], float).reshape(-1, 2) if "time_marks" in hf else np.empty((0, 2))
    marks = marks[np.argsort(marks[:, 0])] if len(marks) else marks
    err = pps_second_error_s(attrs)
    if err and len(marks):
        marks = marks.copy()
        marks[:, 1] -= err
    return marks


def read_recording(path):
    """(t_unix, freq_hz, power[N, nchan], attrs) from a pulsar-mode file."""
    import observation_plot
    with observation_plot.open_readonly(path) as hf:
        attrs = {k: (v.item() if hasattr(v, "item") else v) for k, v in hf.attrs.items()}
        power = np.asarray(hf["power"][:], dtype=np.float32)
        freq = np.asarray(hf["frequency_hz"][:], float)
        marks = read_time_marks(hf, attrs) if "time_marks" in hf else None
        if "overflow_marks" in hf and hf["overflow_marks"].shape[0]:
            attrs["overflows_total"] = int(np.asarray(hf["overflow_marks"][:])[:, 1].sum())
    t0 = float(attrs.get("t0_unix", 0.0))
    dt = float(attrs.get("dt_s", DT_S))
    attrs["n_time_marks"] = int(len(marks)) if marks is not None else 0
    t = row_times(power.shape[0], dt, t0, marks if marks is not None and len(marks) else None)
    return t, freq, power, attrs


def detrend_channels(power, dt_s, window_s=DETREND_S):
    """Each channel divided by its own running median, minus one: the SAW
    tilt, the gain drift and the channel's bandpass level all go, and what
    is left is a fractional excess that can be summed across channels."""
    from scipy.ndimage import median_filter
    n = max(3, int(round(window_s / dt_s)) | 1)
    out = np.empty_like(power, dtype=float)
    for c in range(power.shape[1]):
        base = median_filter(power[:, c].astype(float), size=n, mode="nearest")
        with np.errstate(divide="ignore", invalid="ignore"):
            out[:, c] = power[:, c] / base - 1.0
    out[~np.isfinite(out)] = 0.0
    return out


def clip_rfi(series, sigma=6.0):
    """Zero samples beyond `sigma` robust deviations - interference or a
    dropped block - so they do not land in one phase bin."""
    x = np.asarray(series, float)
    mad = np.median(np.abs(x - np.median(x))) * 1.4826
    if mad <= 0:
        return x, 0
    bad = np.abs(x - np.median(x)) > sigma * mad
    y = x.copy()
    y[bad] = 0.0
    return y, int(bad.sum())


# ---------------------------------------------------------------------------
# folding


def fold(series, phase, nbins=NBINS):
    """Mean of `series` in `nbins` bins of pulse phase."""
    b = np.floor((np.asarray(phase) % 1.0) * nbins).astype(int)
    b = np.clip(b, 0, nbins - 1)
    sums = np.bincount(b, weights=series, minlength=nbins)
    counts = np.bincount(b, minlength=nbins)
    with np.errstate(invalid="ignore", divide="ignore"):
        prof = sums / counts
    prof[counts == 0] = 0.0
    return prof, counts


def profile_snr(profile):
    """(snr, peak_bin, baseline, sigma): the peak over the baseline in units
    of the off-pulse scatter. Baseline and scatter are the median and the
    median absolute deviation (x1.4826) of the whole profile: a pulse a few
    percent wide moves neither, and unlike the standard deviation of the
    lowest bins - which is a truncated distribution's, 0.6 sigma - the MAD
    does not flatter pure noise (that estimator called noise 4.7 sigma)."""
    p = np.asarray(profile, float)
    base = float(np.median(p))
    sig = float(1.4826 * np.median(np.abs(p - base)))
    if sig <= 0:
        return 0.0, int(np.argmax(p)), base, sig
    return float((p.max() - base) / sig), int(np.argmax(p)), base, sig


FINE_BINS = 256         # the fold the matched filter runs on


def matched_snr(series, phase, width_s, period_s, nbins=FINE_BINS):
    """Signal to noise with a boxcar of the pulse's width run over a fine fold:
    the pulse's whole energy against the noise in one pulse width, which is
    what the pulsar radiometer equation counts. The coarse profile's peak bin
    loses a third of it - a 6.6 ms pulse sits inside an 11 ms bin and is split
    across two on average. Returns (snr, peak_phase, profile_fine)."""
    prof, counts = fold(series, phase, nbins)
    w = max(1, int(round(width_s / period_s * nbins)))
    kernel = np.ones(w) / w
    # circular boxcar
    ext = np.concatenate([prof[-w:], prof, prof[:w]])
    sm = np.convolve(ext, kernel, mode="same")[w:-w]
    base = float(np.median(sm))
    sig = float(1.4826 * np.median(np.abs(sm - base)))
    if sig <= 0:
        return 0.0, 0.0, prof
    k = int(np.argmax(sm))
    return float((sm[k] - base) / sig), (k + 0.5) / nbins, prof


def analyse(t, freq_hz, power, pulsar, nbins=NBINS):
    """The whole reduction for one recording against one catalogue pulsar.

    Returns a dict with the summed profile at the predicted period, the
    per-channel profiles, the time-phase
    sub-integrations, the DM-predicted delay per channel, and the numbers.
    """
    dt = float(np.median(np.diff(t))) if len(t) > 1 else DT_S
    det = detrend_channels(power, dt)
    per_chan = det.copy()
    total = per_chan.sum(axis=1) / per_chan.shape[1]
    total, n_clipped = clip_rfi(total)
    p_bary = period_at(t[0]) if pulsar.get("pdot") is not None else pulsar["period_s"]
    if pulsar.get("f0"):
        phase0, p_mean = absolute_phase(t, pulsar, float(np.mean(freq_hz)))
    else:
        phase0, p_mean = phase_track(t, p_bary, pulsar["ra_deg"], pulsar["dec_deg"])
    prof0, counts0 = fold(total, phase0, nbins)
    snr0 = profile_snr(prof0)
    width_s = float(pulsar.get("w50_ms", 6.6)) * 1e-3
    m_snr, m_phase, _ = matched_snr(total, phase0, width_s, p_mean)
    # per-channel profiles, and where their peaks fall
    chan_prof = np.array([fold(clip_rfi(per_chan[:, c])[0], phase0, nbins)[0]
                          for c in range(per_chan.shape[1])])
    # the dispersion delay of each channel relative to the highest frequency
    f_ghz = np.asarray(freq_hz, float) / 1e9
    delay_s = 4.148808e-3 * pulsar["dm"] * (1.0 / f_ghz ** 2 - 1.0 / f_ghz.max() ** 2)
    # sub-integrations: the profile in slices of SUBINT_S, to see it build
    n_sub = max(1, int((t[-1] - t[0]) // SUBINT_S))
    edges = np.linspace(t[0], t[-1] + 1e-6, n_sub + 1)
    subints = np.array([fold(total[(t >= a) & (t < b)], phase0[(t >= a) & (t < b)], nbins)[0]
                        for a, b in zip(edges[:-1], edges[1:])])
    v = observer_velocity_toward(pulsar["ra_deg"], pulsar["dec_deg"], np.array([t[0], t[-1]]))
    return {
        "pulsar": pulsar["name"], "period_bary_s": p_bary, "period_topo_mean_s": p_mean,
        "observer_velocity_m_s": [float(v[0]), float(v[-1])],
        "duration_s": float(t[-1] - t[0] + dt), "dt_s": dt, "n_periods": float(phase0[-1] - phase0[0]),
        "nbins": nbins, "n_clipped": n_clipped,
        "profile_predicted": prof0.tolist(), "snr_predicted": snr0[0], "peak_bin_predicted": snr0[1],
        "snr_matched": m_snr, "matched_phase": m_phase, "matched_width_s": width_s,
        "channel_profiles": chan_prof.tolist(), "channel_freq_hz": np.asarray(freq_hz, float).tolist(),
        "dm_delay_s": delay_s.tolist(), "subints": subints.tolist(), "subint_s": SUBINT_S,
        "duty_expected": None,
    }


BLOCK_ROWS = 600_000     # 10 minutes of rows per read: 38 MB of float32


STREAM_DETREND_S = 1.0  # analyse_file's baseline block (the 408 MHz pipeline's 1 s median)
WEIGHT_S = 1.0          # per-second inverse-variance weighting, as the 408 MHz fold did
SUB_S = 60.0            # sub-profile length: the time-phase panel and the TOA segments are built from these


def _block_times(lo, hi, dt, t0, marks):
    """row_times for rows lo..hi alone, so no whole-run array is built."""
    j = np.arange(lo, hi, dtype=float)
    i = j + ROW_CENTRE                                  # row middles, as row_times
    if not len(marks):
        return t0 + dt * i
    # which mark: by the row's first sample, as row_times' ceil rule
    k = np.clip(np.searchsorted(marks[:, 0], j + 1e-9, side="right") - 1, 0, len(marks) - 1)
    return marks[k, 1] + dt * (i - marks[k, 0])


def _matched_from_profile(prof, width_s, period_s):
    """matched_snr's boxcar statistic on an already-folded fine profile."""
    nb = len(prof)
    w = max(1, int(round(width_s / period_s * nb)))
    ext = np.concatenate([prof[-w:], prof, prof[:w]])
    sm = np.convolve(ext, np.ones(w) / w, mode="same")[w:-w]
    base = float(np.median(sm))
    sig = float(1.4826 * np.median(np.abs(sm - base)))
    if sig <= 0:
        return 0.0, 0.0
    k = int(np.argmax(sm))
    return float((sm[k] - base) / sig), (k + 0.5) / nb


def analyse_file(path, pulsar=None, nbins=NBINS, block_rows=BLOCK_ROWS, toa_bins=None):
    """`analyse` for a recording on disk, in one pass and bounded memory.

    Nothing the length of the run is kept. The first version held the row
    times, the phase and the summed series whole, which on the 16 h run of
    2026-09-27 (57.5 M rows) took the scheduler to 2.8 GB, into swap and ten
    minutes. The one before that held the float64 array and the kernel
    killed the scheduler (09-26). Now each block of rows is timed from the
    radio's marks, phased by interpolating `phase_track` evaluated on 60 s
    knots, divided by its own 1 s block medians, clipped at 6 robust sigma
    (clipped samples get no weight rather than a zero) and weighted by the
    inverse variance of its second, as the 408 MHz pipeline did. On that run
    this gives matched 9.2 / peak bin 9.4 (the first version 9.4 / 9.3), in
    24 s and 260 MB. A 1 s baseline cuts the red noise at 0.1-0.5 Hz from
    7x to 2x white, but the pulse's harmonics lie above it. Everything is
    accumulated into 60 s sub-profiles of the 256-bin fold. The 64-bin
    profile, the matched filter and the time-phase panel all come from those.
    """
    import observation_plot
    with observation_plot.open_readonly(path) as hf:
        attrs = {k: (v.item() if hasattr(v, "item") else v) for k, v in hf.attrs.items()}
        ds = hf["power"]
        n, nchan = ds.shape
        freq = np.asarray(hf["frequency_hz"][:], float)
        marks = read_time_marks(hf, attrs)
        if "overflow_marks" in hf and hf["overflow_marks"].shape[0]:
            attrs["overflows_total"] = int(np.asarray(hf["overflow_marks"][:])[:, 1].sum())
        attrs["n_time_marks"] = int(len(marks))
        injected = attrs.get("inject_period_s") is not None
        if pulsar is None and injected:
            # An artificial pulsar from our own transmitter: folded at its
            # period in the receiver's own time - no Doppler, no ephemeris.
            pulsar = dict(B0329, name="artificial pulsar", period_s=float(attrs["inject_period_s"]),
                          pdot=None, dm=0.0, w50_ms=1e3 * float(attrs["inject_period_s"]) * float(attrs.get("inject_duty", 0.01)),
                          fixed_period=True)
        if pulsar is None:
            pulsar = lookup(attrs.get("pulsar_name") or attrs.get("object_name") or PULSAR_NAME)
        if pulsar is None:
            raise ValueError("this mode folds B0329+54 only; the recording names %r"
                             % (attrs.get("pulsar_name") or attrs.get("object_name")))
        if n < 1000:
            raise ValueError("too few samples to fold (%d rows)" % n)
        dt = float(attrs.get("dt_s", DT_S))
        t0_attr = float(attrs.get("t0_unix", 0.0))
        t_first = float(_block_times(0, 1, dt, t0_attr, marks)[0])
        t_last = float(_block_times(n - 1, n, dt, t0_attr, marks)[0])
        p_bary = period_at(t_first) if pulsar.get("pdot") is not None else pulsar["period_s"]
        if pulsar.get("fixed_period"):
            knots = np.array([t_first, t_last + 1.0])
            phi_k, p_mean = (knots - t_first) / p_bary, p_bary
        else:
            knots = np.arange(t_first, t_last + 120.0, 60.0)
            if pulsar.get("f0"):
                # the same phase zero every night (absolute_phase)
                phi_k, p_mean = absolute_phase(knots, pulsar, float(np.mean(freq)))
            else:
                phi_k, p_mean = phase_track(knots, p_bary, pulsar["ra_deg"], pulsar["dec_deg"])
        fb = FINE_BINS
        nsub = int((t_last - t_first) // SUB_S) + 1
        S = np.zeros((nsub, fb)); C = np.zeros((nsub, fb))
        chan_sum = np.zeros((nchan, nbins)); chan_cnt = np.zeros((nchan, nbins))
        per = max(1, int(round(STREAM_DETREND_S / dt)))
        wper = max(1, int(round(WEIGHT_S / dt)))
        n_clipped = 0
        if toa_bins:
            # a finer fold for timing (pulsar_toa), in the same 60 s pieces
            S1 = np.zeros((nsub, int(toa_bins))); C1 = np.zeros((nsub, int(toa_bins)))
        for i in range(0, n, block_rows):
            x = np.asarray(ds[i:min(n, i + block_rows)], dtype=np.float64)
            m = len(x)
            # 1 s block medians per channel, the tail folded into the last block
            nb_ = max(1, m // per)
            k = np.minimum(np.arange(m) // per, nb_ - 1)
            base = (np.median(x[:nb_ * per].reshape(nb_, per, nchan), axis=1) if m >= per
                    else np.median(x, axis=0)[None, :])
            base[base <= 0] = np.nan
            frac = x / base[k] - 1.0
            frac[~np.isfinite(frac)] = 0.0
            t = _block_times(i, i + m, dt, t0_attr, marks)
            phase = np.interp(t, knots, phi_k)
            b64 = np.clip(np.floor((phase % 1.0) * nbins).astype(np.int64), 0, nbins - 1)
            for c in range(nchan):
                col = frac[:, c]
                mad = 1.4826 * np.median(np.abs(col - np.median(col)))
                good = np.abs(col) <= 6.0 * mad if mad > 0 else np.ones(m, bool)
                chan_sum[c] += np.bincount(b64[good], weights=col[good], minlength=nbins)
                chan_cnt[c] += np.bincount(b64[good], minlength=nbins)
            y = frac.mean(axis=1)
            mad = 1.4826 * np.median(np.abs(y - np.median(y)))
            good = np.abs(y - np.median(y)) <= 6.0 * mad if mad > 0 else np.ones(m, bool)
            n_clipped += int((~good).sum())
            # inverse variance of each second, over its unclipped samples
            sec = np.arange(m) // wper
            g = good.astype(float)
            cnt = np.bincount(sec, weights=g)
            s1 = np.bincount(sec, weights=g * y)
            s2 = np.bincount(sec, weights=g * y * y)
            with np.errstate(invalid="ignore", divide="ignore"):
                var = s2 / cnt - (s1 / cnt) ** 2
            inv = np.where((cnt > 1) & (var > 0), 1.0 / np.where(var > 0, var, 1.0), 0.0)
            w = np.where(good, inv[sec], 0.0)
            sub = np.clip(((t - t_first) // SUB_S).astype(np.int64), 0, nsub - 1)
            fbin = np.clip(np.floor((phase % 1.0) * fb).astype(np.int64), 0, fb - 1)
            S += np.bincount(sub * fb + fbin, weights=w * y, minlength=nsub * fb).reshape(nsub, fb)
            C += np.bincount(sub * fb + fbin, weights=w, minlength=nsub * fb).reshape(nsub, fb)
            if toa_bins:
                tb = int(toa_bins)
                tbin = np.clip(np.floor((phase % 1.0) * tb).astype(np.int64), 0, tb - 1)
                S1 += np.bincount(sub * tb + tbin, weights=w * y, minlength=nsub * tb).reshape(nsub, tb)
                C1 += np.bincount(sub * tb + tbin, weights=w, minlength=nsub * tb).reshape(nsub, tb)
    group = fb // nbins
    s_all = S.sum(axis=0); c_all = C.sum(axis=0)
    fine = np.where(c_all > 0, s_all / np.maximum(c_all, 1e-300), 0.0)
    s64 = s_all.reshape(nbins, group).sum(axis=1); c64 = c_all.reshape(nbins, group).sum(axis=1)
    prof0 = np.where(c64 > 0, s64 / np.maximum(c64, 1e-300), 0.0)
    snr0 = profile_snr(prof0)
    width_s = float(pulsar.get("w50_ms", 6.6)) * 1e-3
    m_snr, m_phase = _matched_from_profile(fine, width_s, p_mean)
    n_periods = float(np.interp(t_last, knots, phi_k) - np.interp(t_first, knots, phi_k))
    per_sub = max(1, int(round(SUBINT_S / SUB_S)))
    ns2 = nsub // per_sub

    def _subints(SS, CC, fallback):
        if not ns2:
            return fallback[None, :]
        s2 = SS[:ns2 * per_sub].reshape(ns2, per_sub, nbins, group).sum(axis=(1, 3))
        c2 = CC[:ns2 * per_sub].reshape(ns2, per_sub, nbins, group).sum(axis=(1, 3))
        return np.where(c2 > 0, s2 / np.maximum(c2, 1e-300), 0.0)

    # at the predicted period and the absolute phase
    subints = _subints(S, C, prof0)
    chan_prof = np.where(chan_cnt > 0, chan_sum / np.maximum(chan_cnt, 1), 0.0)
    f_ghz = freq / 1e9
    delay_s = 4.148808e-3 * pulsar["dm"] * (1.0 / f_ghz ** 2 - 1.0 / f_ghz.max() ** 2)
    v = (np.zeros(2) if pulsar.get("fixed_period")
         else observer_velocity_toward(pulsar["ra_deg"], pulsar["dec_deg"], np.array([t_first, t_last])))
    r = {
        "pulsar": pulsar["name"], "period_bary_s": p_bary, "period_topo_mean_s": p_mean,
        "observer_velocity_m_s": [float(v[0]), float(v[-1])],
        "duration_s": float(t_last - t_first + dt), "dt_s": dt, "n_periods": n_periods,
        "nbins": nbins, "n_clipped": n_clipped, "nchan": int(nchan),
        "profile_predicted": prof0.tolist(), "snr_predicted": snr0[0], "peak_bin_predicted": snr0[1],
        "snr_matched": m_snr, "matched_phase": m_phase, "matched_width_s": width_s,
        "channel_profiles": chan_prof.tolist(), "channel_freq_hz": freq.tolist(),
        "dm_delay_s": delay_s.tolist(), "subints": subints.tolist(), "subint_s": per_sub * SUB_S,
        "duty_expected": None,
    }
    if toa_bins:
        # numpy, not lists: for pulsar_toa only, never serialised to the page
        r["toa"] = {"S": S1, "C": C1, "sub_t0": t_first + SUB_S * np.arange(nsub), "sub_s": SUB_S,
                    "knots": knots, "phi_k": phi_k, "p_mean": p_mean, "freq_hz": float(np.mean(freq)),
                    "bw_hz": float(attrs.get("sample_rate_hz") or attrs.get("channel_width_hz", 0.0) * nchan),
                    "dt_s": dt, "t_first": t_first, "t_last": t_last}
    return r, attrs


PRESTO_BIN = "/home/astro/radioconda/envs/presto/bin"   # conda-forge presto-pulsar, own env
# prepfold rebuilt from source with tools/presto_acre_road.patch, so a .fil with
# telescope_id 82 is named "Acre Road SRT" and PRESTO knows the site's ITRF
# position. Its patched libpresto.so sits beside it ($ORIGIN comes first in its
# rpath); everything else it loads from the presto environment. Falls back to
# the stock prepfold, which calls the telescope "Unknown", if it is missing.
PREPFOLD_ACRE = "/home/astro/opt/presto-acre/bin/prepfold"


def prepfold_path():
    return PREPFOLD_ACRE if os.path.exists(PREPFOLD_ACRE) else os.path.join(PRESTO_BIN, "prepfold")


def run_topocentric_period(path):
    """(mean topocentric period, first row time, duration, (f, fd, fdd)) for a
    recording, from its attributes and time marks only - four hours of rows
    are 900 MB and none of them is needed for this.

    (f, fd, fdd) is a cubic fit to the topocentric phase over the run, about
    its first sample: what prepfold's -f/-fd/-fdd take, since prepfold folds
    at a period (and derivatives) held from the start rather than integrating
    the site's changing velocity as our own fold does. A single period leaves
    up to 0.0015 cycles (1 ms) of curvature over four hours - Earth's
    rotation is largest near transit - which is a tenth of a profile bin for
    the fold but the whole TOA error for timing (issue #48); f+fd+fdd leaves
    under 1e-5 cycles."""
    import observation_plot
    with observation_plot.open_readonly(path) as hf:
        a = dict(hf.attrs)
        n = int(hf["power"].shape[0])
        marks = read_time_marks(hf, a)
    dt = float(a.get("dt_s", DT_S))
    t0 = float(marks[0, 1] - dt * marks[0, 0]) if len(marks) else float(a.get("t0_unix", 0.0))
    t = np.linspace(t0, t0 + n * dt, 400)
    # the same phase model as our own fold (absolute_phase, at the recording's
    # frequency), so the two folds cannot disagree about the pulsar
    phase, p_topo = absolute_phase(t, B0329, float(a.get("center_freq_hz") or 1413e6))
    c = np.polyfit(t - t0, phase - phase[0], 3)  # phase = c0 x^3 + c1 x^2 + c2 x + c3
    f, fd, fdd = c[2], 2 * c[1], 6 * c[0]
    return p_topo, t0, n * dt, (float(f), float(fd), float(fdd))


def presto_phase_offset(path):
    """The absolute phase at the .fil's first sample: prepfold counts phase
    from there, so -phs with this puts its pulse where ours is, at 0.5."""
    import observation_plot
    with observation_plot.open_readonly(path) as hf:
        a = dict(hf.attrs)
        marks = read_time_marks(hf, a)
    dt = float(a.get("dt_s", DT_S))
    t0 = float(marks[0, 1] - dt * marks[0, 0]) if len(marks) else float(a.get("t0_unix", 0.0))
    ph, _ = absolute_phase(np.array([t0, t0 + 60.0]), B0329, float(a.get("center_freq_hz") or 1413e6))
    return float(ph[0] % 1.0)


def _nchan(path):
    import observation_plot
    with observation_plot.open_readonly(path) as hf:
        return int(hf["power"].shape[1])


def presto_fold(path, out_dir, timeout_s=1800):
    """Export `path` to a .fil and fold it with PRESTO's prepfold at the
    topocentric period and the catalogue DM, no search (DM is not constrained
    by 8 MHz at 1.4 GHz; left to search, prepfold wanders to DM thousands).
    Run at the lowest CPU priority. Returns (png_path, summary dict)."""
    import glob
    import subprocess
    import sigproc_export
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(path))[0]
    fil = os.path.join(out_dir, stem + ".fil")
    if not os.path.exists(fil) or os.path.getmtime(fil) < os.path.getmtime(path):
        sigproc_export.export(path, fil)
    p_topo, t0, dur, (f, fd, fdd) = run_topocentric_period(path)
    for old in glob.glob(os.path.join(out_dir, stem + "_prepfold*")):
        os.remove(old)
    # -f/-fd/-fdd at the first sample, not a single period: see run_topocentric_period.
    phs = presto_phase_offset(path)
    cmd = ["nice", "-n", "19", prepfold_path(), "-topo",
           "-f", "%.15f" % f, "-fd", "%.6e" % fd, "-fdd", "%.6e" % fdd, "-phs", "%.6f" % phs,
           "-dm", "%.4f" % B0329["dm"], "-n", "64", "-nsub", str(min(16, _nchan(path))),
           "-nosearch", "-scaleparts", "-noxwin", "-o", stem + "_prepfold", os.path.basename(fil)]
    env = dict(os.environ, PATH=PRESTO_BIN + os.pathsep + os.environ.get("PATH", ""))  # ghostscript for the .png
    res = subprocess.run(cmd, cwd=out_dir, capture_output=True, text=True, timeout=timeout_s, env=env)
    pngs = glob.glob(os.path.join(out_dir, stem + "_prepfold*.pfd.png"))
    if res.returncode != 0 or not pngs:
        raise RuntimeError("prepfold failed (%d): %s" % (res.returncode, (res.stderr or res.stdout)[-400:]))
    summary = {"p_topo_s": p_topo, "f_hz": f, "fd_hz_s": fd, "fdd_hz_s2": fdd, "duration_s": dur,
               "png": pngs[0], "prepfold": prepfold_path()}
    bp = glob.glob(os.path.join(out_dir, stem + "_prepfold*.pfd.bestprof"))
    if bp:
        for line in open(bp[0]):
            if "Reduced chi-sqr" in line:
                summary["reduced_chi2"] = float(line.split("=")[1])
            if "Prob(Noise)" in line and "(" in line:
                summary["prob_noise"] = line.split("<")[-1].strip()
    return pngs[0], summary


# ---------------------------------------------------------------------------
# plot


BOLTZMANN = 1.380649e-23
ON_PULSE_HALF_WIDTH_S = 0.030       # the pulse and its outriders (W10 is 47 ms)


def calibration_in_force():
    """The calibration now on file, as recording attributes: `cal_t_sys_k`
    and `cal_t_sys_utc` from gain_calibration.json, `cal_effective_area_m2`
    and `cal_beam_utc` from the measured beam. {} when no T_sys has been
    measured - a fallback constant is not worth recording as a calibration.
    The receiver writes this into every pulsar recording at its start, so the
    file carries the scale it was taken under (2026-09-30)."""
    import observatory                     # puts astro_simulator/ on the path
    import instrument
    t = instrument.measured_t_sys_k(default=float("nan"))
    if not math.isfinite(t):
        return {}
    out = {"cal_t_sys_k": float(t), "cal_effective_area_m2": float(observatory.effective_area_m2())}
    try:
        with open(instrument._GAIN_CALIBRATION) as fh:
            out["cal_t_sys_utc"] = str(json.load(fh).get("created_utc") or "")
    except (OSError, ValueError):
        pass
    beam = instrument.measured_beam()
    if beam and beam.get("measured_utc"):
        out["cal_beam_utc"] = str(beam["measured_utc"])
    return out


def radiometer_scale(attrs=None):
    """(T_sys in K, K per Jy, where from) for turning the fold into physical
    units: the recording's own `cal_*` attributes when it has them (written at
    its start, from 2026-09-30), else the calibration in force now, which is
    right for every run since the 09-25 calibration and wrong for anything
    re-plotted across a re-calibration - hence 'recorded' / 'current'.

    The fold is the fractional excess over the off-pulse total power, so the
    antenna temperature is that fraction times the system temperature, which
    is measured on the H I band at 8 Msps - an approximation for the 32 MHz
    pulsar band, where T_sys is not separately measured. K per Jy is A_e / 2k
    for one linear polarisation of an unpolarised source, A_e from the measured
    beam (lambda^2 / Omega, which is frequency-independent to first order for
    a fixed aperture). B0329's V/I of -0.34 makes the single feed's share
    uncertain besides. (None, None, '') when there is no calibration at all."""
    a = attrs or {}
    if "cal_t_sys_k" in a and "cal_effective_area_m2" in a:
        t, ae, where = float(a["cal_t_sys_k"]), float(a["cal_effective_area_m2"]), "recorded"
    else:
        c = calibration_in_force()
        if not c:
            return None, None, ""
        t, ae, where = c["cal_t_sys_k"], c["cal_effective_area_m2"], "current"
    return t, ae / (2 * BOLTZMANN) * 1e-26, where


def mean_flux_mjy(profile, period_s, t_sys_k, k_per_jy):
    """Period-averaged flux density from a baseline-zeroed fractional profile:
    the on-pulse area (within ON_PULSE_HALF_WIDTH_S of phase 0.5) over the
    whole period, and its error from the off-pulse scatter. (mJy, mJy)."""
    p = np.asarray(profile, float)
    nb = len(p)
    ph = (np.arange(nb) + 0.5) / nb
    on = np.abs(ph - 0.5) < ON_PULSE_HALF_WIDTH_S / period_s
    off = np.abs(ph - 0.5) > 0.1
    sig = 1.4826 * np.median(np.abs(p[off] - np.median(p[off])))
    scale = t_sys_k / k_per_jy * 1e3
    return float(p[on].sum() / nb * scale), float(sig * math.sqrt(on.sum()) / nb * scale)


OBSERVATORY_TZ = "Europe/London"


def local_time_ticks(t0_unix, span_min, max_ticks=10):
    """Ticks for an axis in minutes from `t0_unix`, placed on whole hours of
    the observatory's local time: (positions in minutes, 'HH:MM' labels,
    zone name - 'GMT', 'BST', or 'GMT/BST' for a run across a clock
    change). Every 1, 2, 3, 4 or 6 h, whichever keeps the count in hand."""
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(OBSERVATORY_TZ)
    t0 = datetime.fromtimestamp(float(t0_unix), tz=timezone.utc)
    t1 = t0 + timedelta(minutes=float(span_min))
    hours = span_min / 60.0
    step = next((h for h in (1, 2, 3, 4, 6) if hours / h <= max_ticks), 12)
    # whole local hours, stepped in real (UTC) time so a clock change neither
    # doubles nor drops a tick
    t = t0.astimezone(tz).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    t = t.astimezone(timezone.utc)
    pos, labels = [], []
    while t <= t1:
        loc = t.astimezone(tz)
        if loc.hour % step == 0:
            pos.append((t - t0).total_seconds() / 60.0)
            labels.append(loc.strftime("%H:%M"))
        t += timedelta(hours=1)
    names = []
    for x in (t0, t1):
        n = x.astimezone(tz).tzname()
        if n not in names:
            names.append(n)
    return pos, labels, "/".join(names)


def _utc_span(t0, t1):
    """'2026-10-15 17:36 - 2026-10-16 11:10 UTC', or with the date once when
    both ends fall on the same UTC day."""
    from datetime import datetime, timezone
    a = datetime.fromtimestamp(float(t0), tz=timezone.utc)
    b = datetime.fromtimestamp(float(t1), tz=timezone.utc)
    if a.date() == b.date():
        return "%s-%s UTC" % (a.strftime("%Y-%m-%d %H:%M"), b.strftime("%H:%M"))
    return "%s - %s UTC" % (a.strftime("%Y-%m-%d %H:%M"), b.strftime("%Y-%m-%d %H:%M"))


def _stack_alignment_label(aligned):
    """The legend's second line: how the nights of the stack were lined up."""
    if not aligned:
        return ""
    if aligned["method"] == "timing":
        return "\naligned on the timing fit and %d residuals" % aligned["n_resid"]
    return "\naligned for %+.2f ms/day of drift" % (aligned["slope"] * period_at(aligned["t_ref"]) * 1e3)


def being_written(path):
    """Whether the receiver still has the recording open for writing.

    A plain open is refused while the writer holds the file (it is in SWMR
    mode, which readers must ask for), and allowed once it has closed it."""
    import h5py
    try:
        h5py.File(path, "r").close()
        return False
    except (BlockingIOError, OSError):
        return True


def plot_recording(path, out_path, pulsar=None, pdf_path=None):
    """Reduce a pulsar-mode recording and draw it.

    Left, this run: its profile at the predicted period and the absolute
    phase (two periods, the pulse at 0.5), and below it the sub-integrations
    on exactly the same phase axis, bin for bin, so a drifting or jumping
    pulse shows as a slanted or broken line under the profile. Right, every
    run so far: the profile of all pulsar recordings added at the absolute
    phase with the EPN template fitted over it, and the timing residuals of
    the whole-run TOAs with the fitted (or held) P and Pdot.

    One fold serves all of it (analyse_file with the 1024-bin timing fold);
    for a recording in the observations folder it also writes this run's
    TOAs to the .tim file and caches its profile for the stack. A file
    anywhere else - a test's - gets the left panels only.
    """
    import plot_backend
    plot_backend.use_headless()
    import matplotlib.pyplot as plt
    import pulsar_toa as T
    r, attrs = analyse_file(path, pulsar, toa_bins=T.TOA_BINS)
    timing = T.in_observations(path)
    acc = fitres = None
    if timing:
        try:
            # Profile first: a piece of a pulsar-monitor session needs its own
            # stored beside the others for the session's combined TOA. Not for
            # a run still recording: its partial TOAs are replaced when it
            # ends anyway, and writing them changes pulsar_timing/, which is
            # part of every pulsar plot's cache key - looking at the live run
            # threw away the finished run's pre-rendered plot (2026-11-16).
            if not being_written(path):
                T.cache_profile(path, r["toa"], attrs)
                toas = T.writable(T.timing_toas(path, (r, attrs), segments=4))
                if toas:
                    T.write_tim(toas)
            fitres = T.timing_fit()
            acc = T.accumulated_profile(fold_missing=True, calibrated=True, timing=fitres)
        except Exception as exc:                          # noqa: BLE001 - the plot still draws
            fitres = {"error": str(exc)}
    toa = r.pop("toa")
    # The template S/N two ways: the noise-weighted fold, and with the
    # scintillation weights the TOA uses (pulsar_toa.scintillation_weights).
    tm_run = T.template(T.TOA_BINS, toa["dt_s"], toa["bw_hz"] or 8e6, toa["freq_hz"])
    f_sw, sw_info = T.scintillation_weights(toa["S"], toa["C"], tm_run)
    s_eq, c_eq = toa["S"].sum(axis=0), toa["C"].sum(axis=0)
    snr_eq = T.fit_shift(np.where(c_eq > 0, s_eq / np.maximum(c_eq, 1e-300), 0.0), tm_run)["snr"]
    if sw_info["applied"]:
        s_w, c_w = T.weighted_sums(toa["S"], toa["C"], f_sw)
        snr_w = T.fit_shift(np.where(c_w > 0, s_w / np.maximum(c_w, 1e-300), 0.0), tm_run)["snr"]
        snr_line = "template S/N %.1f, %.1f scintillation-weighted" % (snr_eq, snr_w)
    else:
        snr_line = "template S/N %.1f (not weighted: %s)" % (snr_eq, sw_info["reason"])
    nb = r["nbins"]
    edges = np.linspace(0.0, 2.0, 2 * nb + 1)

    fig = plt.figure(figsize=(16, 10))
    gs = fig.add_gridspec(2, 2, height_ratios=[1, 1.15], hspace=0.32, wspace=0.26,   # room for two colour bars
                          left=0.05, right=0.985, top=0.9, bottom=0.07)
    a0 = fig.add_subplot(gs[0, 0])
    a1 = fig.add_subplot(gs[1, 0], sharex=a0)

    # this run's profile, folded at the predicted period and absolute phase
    # Baseline at zero - the off-pulse median, |phase - 0.5| > 0.1 - so the
    # axis is the pulse's own excess; baseline=None below so matplotlib does
    # not pin the axis at zero and cut off the noise that dips below it.
    ph64 = (np.arange(nb) + 0.5) / nb
    off64 = np.abs(ph64 - 0.5) > 0.1
    # Lined up on the timing fit, as the stack is (2026-12-11): the fold's
    # hard-wired ephemeris is ~2 parts in 1e9 off in frequency, so each night
    # folded on it lands ~0.17 ms earlier than the last (12 ms early by
    # December). The run is moved by the fitted model's difference from that
    # ephemeris at its middle, not by its own residual, so the residual stays
    # visible; display only, the TOA is fitted on the unmoved fold. Without
    # a fit (a file outside the observations folder) nothing moves.
    shift = 0.0
    align = T.timing_alignment(fitres) if fitres else None
    if align:
        t_mid = 0.5 * (toa["t_first"] + toa["t_last"])
        shift = float(align("", t_mid / 86400.0 + 40587.0))
    p0 = 100 * np.array(r["profile_predicted"])
    if shift:
        p0 = T._rotated(p0, shift)
    p0 = p0 - np.median(p0[off64])
    # Calibrated: % of total power -> antenna temperature (mK), the axis the
    # profile is drawn on. Without a calibration it falls back to %.
    try:
        t_sys, k_jy, cal_where = radiometer_scale(attrs)
    except Exception:                                    # noqa: BLE001 - the plot still draws
        t_sys = k_jy = None; cal_where = ""
    ysc = t_sys * 10.0 if t_sys else 1.0                 # % -> mK
    # One SNR, the matched one at the predicted period (in the title): the
    # peak-bin figure differs by the bin's share of the pulse and only confused.
    a0.stairs(np.concatenate([p0, p0]) * ysc, edges, color="C0", lw=1.6, baseline=None)
    a0.axhline(0, color="k", lw=0.5)
    a0.grid(alpha=0.3)
    if shift:
        a0.text(0.01, 0.97, "phase on the timing fit (%+.1f ms)" % (shift * r["period_topo_mean_s"] * 1e3),
                transform=a0.transAxes, ha="left", va="top", fontsize=8, color="0.3")
    flux = ""
    if t_sys:
        a0.set_ylabel("antenna temperature (mK)")
        s_, e_ = mean_flux_mjy(p0 / 100.0, r["period_topo_mean_s"], t_sys, k_jy)
        flux = "\nmean flux density %.0f +- %.0f mJy  (T_sys %.0f K, A_e %.2f m2)" % (
            s_, e_, t_sys, k_jy * 2 * BOLTZMANN / 1e-26)
    else:
        a0.set_ylabel("excess over the off-pulse level (%)")
    a0.set_title("matched SNR %.1f at the predicted period, %.0f min, %d folds\n%s%s"
                 % (r["snr_matched"], r["duration_s"] / 60, r["n_periods"], snr_line, flux), fontsize=10)
    plt.setp(a0.get_xticklabels(), visible=False)

    # the sub-integrations on the same axis, two periods, pixel edges on the bin edges
    # Each row zeroed at its own off-pulse median and drawn in units of the
    # typical row's noise, clipped at -2..+3. Daytime interference leaves the
    # row noise nearly alone but lifts the row's level, flat across phase, by
    # up to 20x a row's noise by the morning (nights of 10-02 and 10-03); on a
    # 2-98 percentile scale those rows set the range and the rest went flat.
    # The left period is that; the right one (2026-10-16) is the same rows
    # with their level KEPT, on a scale of its own, so the interference the
    # zeroing hides shows as bright bands across the whole phase - drawn the
    # same twice, the panel said nothing the left half had not.
    raw = 100 * np.array(r["subints"])
    if raw.size and shift:
        raw = T._rotated_rows(raw, shift)
    if raw.size:
        sub = raw - np.median(raw[:, off64], axis=1)[:, None]
        sig = np.median(1.4826 * np.median(np.abs(sub[:, off64]), axis=1))
        sig = sig if sig > 0 else 1.0
        top = raw.shape[0] * r["subint_s"] / 60.0
        im = a1.imshow(sub / sig, aspect="auto", origin="lower", interpolation="nearest", cmap="viridis",
                       extent=[0.0, 1.0, 0.0, top], vmin=-2.0, vmax=3.0)
        kept = raw / sig
        # Scaled to the 97th percentile, the brightest rows saturating: the
        # end of a run that reaches into sunrise rose to 60x the row noise
        # and on a full scale left every other band black.
        hi = max(3.0, float(np.percentile(kept, 97)))
        im2 = a1.imshow(kept, aspect="auto", origin="lower", interpolation="nearest", cmap="magma",
                        extent=[1.0, 2.0, 0.0, top], vmin=-2.0, vmax=hi)
        a1.set_ylim(0.0, top)
        a1.axvline(1.0, color="w", lw=1.2)
        for x, label in ((0.5, "baseline removed"), (1.5, "level kept")):
            a1.text(x, 0.985, label, transform=a1.get_xaxis_transform(), ha="center", va="top",
                    fontsize=8, color="w", bbox=dict(facecolor="k", alpha=0.45, lw=0, pad=1.5))
        # in insets beside the panel: ax=a1 would narrow it off the profile's phase axis
        # Both in units of the typical row's noise; the halves' own labels say
        # which is which, so the bars carry no titles.
        cb = fig.colorbar(im, cax=a1.inset_axes([1.01, 0.0, 0.012, 1.0]))
        cb.ax.tick_params(labelsize=7)
        cb2 = fig.colorbar(im2, cax=a1.inset_axes([1.07, 0.0, 0.012, 1.0]), extend="max")
        cb2.ax.tick_params(labelsize=7)
    for a in (a0, a1):
        for x in (0.5, 1.5):
            a.axvline(x, color="w" if a is a1 else "0.5", lw=0.6, ls=":")
        a.set_xlim(0.0, 2.0)
    a1.set_xticks(np.arange(0.0, 2.01, 0.25))
    a1.set_xlabel("pulse phase (absolute; two periods, the pulse at 0.5 and 1.5)")
    if raw.size:
        pos, labels, zone = local_time_ticks(toa["t_first"], top)
        a1.set_yticks(pos)
        a1.set_yticklabels(labels)
        a1.set_ylabel("local time (%s)" % zone)
    else:
        a1.set_ylabel("time from start (min)")
    a1.set_title("%.0f-s sub-integrations, %s" % (r["subint_s"], _utc_span(toa["t_first"], toa["t_last"])),
                 fontsize=10)

    # every run so far, added at the absolute phase
    a2 = fig.add_subplot(gs[0, 1])
    if acc is not None and acc["used"]:
        prof, hours, used = acc["profile"], acc["hours"], acc["used"]
        tm = T.template(T.TOA_BINS, toa["dt_s"], toa["bw_hz"] or 8e6, toa["freq_hz"])
        f = T.fit_shift(prof, tm)
        ph = (np.arange(T.TOA_BINS) + 0.5) / T.TOA_BINS
        off = np.abs(ph - 0.5) > 0.1
        prof = prof - np.median(prof[off])
        k = np.arange(1, T.TOA_BINS // 2 + 1)
        Tk = np.fft.rfft(tm)
        ts = np.fft.irfft(np.concatenate([[Tk[0]], Tk[1:] * np.exp(-2j * np.pi * k * f["tau"])]), n=T.TOA_BINS)
        g = 4                                             # shown at 256 bins, fitted at 1024
        # In mK when calibrated, else in units of the fitted template's peak.
        model = f["b"] * (ts - np.median(ts[off]))
        unit = float(np.max(model)) if np.max(model) > 0 else 1.0
        # Each night on its own T_sys (its recorded calibration, else the one
        # in force): acc["kelvin"] is the same weighted sum with every run's
        # fraction converted first; the template is drawn at the stack's
        # weighted-mean T_sys.
        cal = acc.get("kelvin") is not None
        ysc2 = acc["t_sys_mean_k"] * 1e3 if cal else 1.0 / unit
        pk = (acc["kelvin"] - np.median(acc["kelvin"][off])) * 1e3 if cal else prof * ysc2
        shown = pk.reshape(-1, g).mean(axis=1)
        a2.stairs(shown, np.linspace(0, 1, T.TOA_BINS // g + 1),
                  color="C0", lw=1.2, baseline=None, label="all runs (%d, %.1f h)" % (len(used), hours)
                  + _stack_alignment_label(acc.get("aligned")))
        a2.axhline(0, color="k", lw=0.5)
        # in the data's own 2.8 ms steps: a smooth line at the fit's 0.7 ms
        # showed the template's narrow peaks, which no 2.8 ms step can, and
        # made the data look smoother than it is (2026-12-09)
        a2.stairs((model * ysc2).reshape(-1, g).mean(axis=1), np.linspace(0, 1, T.TOA_BINS // g + 1),
                  color="C3", lw=1.0, alpha=0.7, baseline=None, label="EPN 1410 MHz, fitted, same steps")
        a2.axvline(0.5, color="0.5", lw=0.6, ls=":")
        a2.set_xlim(0.25, 0.75)                          # the pulse and its outriders, stretched
        fw = T.fit_shift(acc["profile_weighted"], tm) if acc.get("profile_weighted") is not None else None
        a2.set_title("accumulated profile: template SNR %.1f%s" % (
            f["snr"], ", %.1f scintillation-weighted" % fw["snr"] if fw else ""), fontsize=10)
        # the template's peak near the top, the noise below zero in view, room for the legend
        top = unit * ysc2
        mid = (np.arange(len(shown)) + 0.5) / len(shown)
        vis = shown[(mid > 0.25) & (mid < 0.75)]             # the limits from what is on screen
        a2.set_ylim(min(float(np.min(vis)) * 1.15, -0.1 * top), max(1.2 * top, float(np.max(vis)) * 1.08))
        a2.legend(fontsize=8, loc="upper left")
        if cal:
            pj = acc["jansky"] - np.median(acc["jansky"][off])
            s_, e_ = mean_flux_mjy(pj, r["period_topo_mean_s"], 1.0, 1.0)
            a2.text(0.99, 0.97, "mean flux density\n%.0f +- %.0f mJy" % (s_, e_), transform=a2.transAxes,
                    ha="right", va="top", fontsize=8,
                    bbox=dict(boxstyle="round", fc="white", ec="0.7", alpha=0.9))
    else:
        a2.text(0.5, 0.5, "the accumulated profile covers the observatory's own\nrecordings only",
                ha="center", va="center", transform=a2.transAxes, color="0.4")
    a2.set_xlabel("pulse phase (absolute)"); a2.grid(alpha=0.3)
    a2.set_ylabel("antenna temperature (mK)" if acc is not None and acc.get("kelvin") is not None
                  else "relative to the template peak")

    # timing residuals and the fitted period
    a3 = fig.add_subplot(gs[1, 1])
    if fitres and not fitres.get("error"):
        mjd = np.array(fitres["mjd"]); res = np.array(fitres["resid_us"]) / 1e3
        err = np.array(fitres["err_us"]) / 1e3; whole = np.array(fitres["whole"], bool)
        m0 = np.floor(mjd.min()) if len(mjd) else 0.0
        raw = np.array(fitres.get("err_raw_us", fitres["err_us"])) / 1e3
        # One TOA per day (red, fitted) - over weeks these show the pulsar and
        # the model, timing noise included - and that day's segments
        # (grey), a check on how its arrival times behave within the run. A
        # day TOA's bar is the error the fit weights it by: statistical, plus
        # the clock term (EQUAD) for a host-clock run, so a host-clock run
        # never looks better than a PPS one of lower S/N (2026-09-29; drawn
        # as one bar since 2026-10-01). Segments share their run's clock
        # offset, so they carry no clock term among themselves and get none.
        if (~whole).any():
            a3.errorbar(mjd[~whole] - m0, res[~whole], raw[~whole], fmt=".", color="0.6", ms=5, lw=0.8,
                        label="segments")
        if whole.any():
            a3.errorbar(mjd[whole] - m0, res[whole], err[whole], fmt="o", color="C3",
                        ms=7, lw=1.4, capsize=3, label="day TOA")
        a3.legend(fontsize=8, loc="lower left")
        a3.axhline(0, color="k", lw=0.5)
        outer = np.where(whole, err, raw)
        lo_y = float(np.min(res - outer)); hi_y = float(np.max(res + outer))
        span_y = max(hi_y - lo_y, 1.0)
        a3.set_ylim(lo_y - 0.4 * span_y, hi_y + 0.75 * span_y)       # room for the legend below, the numbers above
        # An arrow under the day TOA of the run drawn on the left: its
        # session's TOA for a pulsar-monitor piece, else the recording's own.
        session = str(attrs.get("pulsar_session", "") or "")
        mine = (T.SESSION_PREFIX + session) if session else os.path.basename(path)
        names = list(fitres["names"])
        if mine in names:
            i = names.index(mine)
            y0, y1 = a3.get_ylim()
            tip = res[i] - err[i] - 0.03 * (y1 - y0)
            a3.annotate("", xy=(mjd[i] - m0, tip), xytext=(mjd[i] - m0, tip - 0.1 * (y1 - y0)),
                        arrowprops=dict(arrowstyle="-|>", color="k", lw=1.2))
        a3.set_xlabel("MJD - %d" % m0); a3.set_ylabel("residual (ms)")
        # Calendar dates along the top, for finding a night's recording by
        # its date. Matplotlib's date numbers count days from 1970-01-01,
        # which is MJD 40587. Ticks fall on UTC midnights at an even step;
        # AutoDateLocator restarts its step at every month, so 29 Sep was
        # followed by 01 Oct and then 05 Oct.
        import matplotlib.dates as mdates
        from matplotlib.ticker import FixedLocator
        top = a3.secondary_xaxis("top", functions=(lambda x: x + m0 - 40587.0,
                                                   lambda d: d - m0 + 40587.0))
        lo_x, hi_x = a3.get_xlim()
        step = next(s for s in (1, 2, 3, 7, 14, 28, 56, 91, 182, 364, 728)
                    if (hi_x - lo_x) / s <= 7)
        days = np.arange(np.ceil(lo_x), np.floor(hi_x) + 1, step)
        top.xaxis.set_major_locator(FixedLocator(days + m0 - 40587.0))
        top.xaxis.set_major_formatter(mdates.DateFormatter("%d %b" if hi_x - lo_x < 300 else "%b %Y"))
        top.tick_params(labelsize=8)
        free = fitres["free"]
        pl = ("P    = %.12f s" % fitres["P"]) + (" +- %.2e (fitted)" % fitres["P_err"] if "F0" in free else "  (catalogue, held)")
        pdl = ("Pdot = %.4e" % fitres["Pdot"]) + (" +- %.1e (fitted)" % fitres["Pdot_err"] if "F1" in free else "  (catalogue, held)")
        need = ("" if "F1" in free else
                "\nP fitted once 3 runs span a day; Pdot once 4 span 3 weeks" if not free else
                "\nPdot fitted once 4 runs span 3 weeks")
        chi = ("chi2 %.1f / %d dof" % (fitres["chi2"], fitres["dof"])) if fitres.get("chi2") is not None else ""
        a3.text(0.99, 0.98, "%s\n%s\nat MJD %.3f (barycentric)\n%d day TOAs over %.1f d  %s%s"
                % (pl, pdl, fitres["pepoch"], fitres["n_whole"], fitres["span_days"], chi, need),
                transform=a3.transAxes, ha="right", va="top", fontsize=8, family="monospace",
                bbox=dict(boxstyle="round", fc="white", ec="0.7", alpha=0.9))
        a3.set_title("timing residuals (PINT): one TOA per day's run, fitted", fontsize=10)
    else:
        a3.text(0.5, 0.5, (fitres or {}).get("error") or "timing covers the observatory's own recordings only",
                ha="center", va="center", transform=a3.transAxes, color="0.4")
    a3.grid(alpha=0.3)

    fig.suptitle("%s  %s   %d overflows, %d time marks%s%s" % (
        os.path.basename(path), attrs.get("obs_name", ""),
        int(attrs.get("overflows_total", 0)), int(attrs.get("n_time_marks", 0)),
        "  (exact)" if int(attrs.get("time_marks_exact", 0)) else "",
        ";  clock: %s" % attrs.get("time_source", "host")), fontsize=10)
    fig.savefig(out_path, dpi=90, bbox_inches="tight")
    plot_backend.save_pdf(fig, pdf_path, bbox_inches="tight")   # the sub-integrations stay a raster in it
    plt.close(fig)
    return r


def main():
    import argparse
    p = argparse.ArgumentParser(description="fold a pulsar-mode recording")
    p.add_argument("recording"); p.add_argument("--out", default=None)
    args = p.parse_args()
    out = args.out or os.path.splitext(args.recording)[0] + "_fold.png"
    r = plot_recording(args.recording, out)
    print(json.dumps({k: v for k, v in r.items() if not isinstance(v, list)}, indent=1))
    print("plot:", out)


if __name__ == "__main__":
    main()
