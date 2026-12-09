#!/usr/bin/env python3
"""Times of arrival for B0329+54 from pulsar-mode recordings, and the .tim file.

The recording is folded at the absolute phase (`pulsar_fold.absolute_phase`,
the same zero every run) into 1024 bins per 60 s; the profile of a span is
matched against a template by a least-squares fit of a shift, amplitude and
offset (Taylor 1992, done in the Fourier domain so the shift is continuous,
not a bin), and the shift becomes a topocentric UTC arrival time at the
observing frequency. Barycentring and dispersion are left to the timing
program (PINT or tempo2), which does them from the par file; ours are used
only to fold.

Template: the EPN 1410 MHz profile (von Hoensbroech & Xilouris 1997, hx97b),
smoothed exactly as our system smooths - one row, the dispersion sweep
across our band, one fold bin - and placed with its main peak at phase 0.5,
which is where `absolute_phase`'s offset puts the pulse. It is noise-free and
independent of our data, so it cannot pull a TOA toward our own noise. Our
single feed sees I plus some mixture of Q, U and V (V/I -0.34 at the peak),
so our profile's shape differs slightly: a constant difference is absorbed by
the timing fit's phase; one that changes with parallactic angle would show
as TOAs that depend on hour angle - test for it.

Precision: for a resolved pulse the fold's bin width drops out, and the error
is about 0.6 x FWHM / (matched S/N), ~0.45 ms for the first 16 h detection.

    python pulsar_toa.py data/observations/20260926_203116_pulsar.h5 [--segments 4] [--no-write]
"""
import json
import math
import os
import re
import time

import numpy as np

import pulsar_fold as PF

HERE = os.path.dirname(os.path.abspath(__file__))
TOA_BINS = 1024
# tracked in git (data/ is not): the timing depends on it. Source and licence
# in pulsar_templates/README.md.
TEMPLATE_FILE = os.path.join(HERE, "pulsar_templates", "b0329_1410_epn_hx97b.npz")
TEMPLATE_NAME = "epn_hx97b_1410"
# In git, unlike data/: the TOAs and the folded profiles are the hard-won
# product - 16 h of telescope time each - where a raw recording is, in the
# end, re-observable. Plotting writes here; committing stays a person's act.
TOA_DIR = os.path.join(HERE, "pulsar_timing")
# One TOA per run or pulsar-monitor session, and nothing else: what any
# timing program should fit. The segments are the same photons again, so they
# live in a file of their own - in one file PINT, tempo2 or pintk would count
# a run twice, and nothing in the format can tell them not to (2026-09-28).
TIM_FILE = os.path.join(TOA_DIR, "b0329.tim")
# A pulsar-monitor session can come in pieces - a booking or a hand-started
# job interrupts it and the monitor resumes afterwards - and every piece
# carries `pulsar_session`, when its window opened. The session's TOA is
# fitted on the pieces' folds added at the absolute phase
# (`session_<session>`), one per session as for an unbroken run; each piece's
# own TOA (`<recording>_p`) goes with the segments, a check on the same data
# rather than more of it. "Session", not "night": B0329+54 is circumpolar
# here and the window follows it round the clock, a daytime run from
# December. Named `night_<session>` until 2026-10-09; _read_tim renames those
# lines as it reads, so an old line can never sit beside its new name.
SEGMENT_NAME = re.compile(r"_(s\d+|p)$")
PIECE_SUFFIX = "_p"
SESSION_PREFIX = "session_"
LEGACY_SESSION_PREFIX = "night_"
PAR_FILE = os.path.join(TOA_DIR, "B0329+54.par")
# Our site as a PINT observatory (pint_tools.register_site), at the surveyed
# position rather than PINT's own "acre", which is 49 m away.
SITE_CODE = "ar"
# Below this a template fit can lock onto a noise feature and its error stops
# being Gaussian, so the TOA is not written: a faint run adds nothing but a
# wrong point to the timing fit (whole runs and segments alike).
MIN_TOA_SNR = 6.0
# A 4 h segment (`_sN`) needs more. The fit searches every phase and reports
# the best, and on a faint segment the best can be noise: eight segments to
# 2026-10-19 locked off-phase at S/N 3.0-4.8, and the 10-19 run's last one at
# 6.1, 0.61 of a period out, while its own run sat at the predicted phase.
# No run or session TOA has ever landed off-phase, so they keep 6.
MIN_SEGMENT_SNR = 7.0
SEGMENT_ONLY = re.compile(r"_s\d+$")


def min_snr(name):
    """The S/N a TOA of this name must reach to be written."""
    return MIN_SEGMENT_SNR if SEGMENT_ONLY.search(name) else MIN_TOA_SNR


def writable(toas):
    """The TOAs that clear their threshold (min_snr) on the EQUAL-weight S/N:
    the scintillation weights may sharpen a detection, never create one
    (2026-12-07: interference persisting through the last half hour of
    10-04's run took a 4.8 segment to 9.2 under the weights, 8.6 ms off)."""
    return [t for t in toas if t.get("snr_equal", t["snr"]) >= min_snr(t["name"])]


WEIGHTED_PHASE_SIGMA = 3.0     # weighted and equal fits further apart than this: the equal fit is used


SAME_DATA_FLOOR = 0.3          # the difference's error is never taken below this fraction of the equal fit's


def _choose_fit(fit_w, fit_e):
    """The weighted fit unless it moved the phase: (fit, used_weights,
    reason). Weights that follow the pulsar change a TOA's precision, not its
    phase; a weighted phase more than WEIGHTED_PHASE_SIGMA errors from the
    equal one means they followed something else.

    The two fits are of the SAME data, so their honest difference is far
    smaller than either error: sqrt(sigma_equal^2 - sigma_weighted^2), the
    Hausman form, for a weighted fit that is the more precise of the two.
    Floored at SAME_DATA_FLOOR x sigma_equal, so a run the weights barely
    help cannot fail on rounding. The first version used the two errors in
    quadrature, as if independent, and passed 30-31 Oct's 1.6 ms move (5.5
    sigma on the same-data error) and three others (2026-12-07)."""
    d = (fit_w["tau"] - fit_e["tau"] + 0.5) % 1.0 - 0.5
    se, sw = fit_e["sigma_tau"], fit_w["sigma_tau"]
    err = math.sqrt(max(se * se - sw * sw, (SAME_DATA_FLOOR * se) ** 2))
    if err > 0 and abs(d) > WEIGHTED_PHASE_SIGMA * err:
        return fit_e, False, "weighted phase %.1f sigma (same-data) from the equal one" % (abs(d) / err)
    return fit_w, True, ""
HOST_CLOCK_EQUAD_US = 2000.0      # NTP root distance ~1-4 ms (timesyncd), until the PPS
PROFILE_CACHE_DIR = os.path.join(TOA_DIR, "profiles")    # one folded profile per recording
OBS_DIR = os.path.join(HERE, "data", "observations")
PINT_PY = "/home/astro/radioconda/envs/pint/bin/python"
SEGMENT_SUFFIX = "_s"             # tim names: <recording> for the run, <recording>_sN per segment

# The frequency a TOA refers to (2026-10-04). The band is summed into one
# channel, so the pulse in it is every frequency's pulse weighted by the
# receiver's gain and the pulsar's spectrum, and it peaks when the pulse
# reaches an effective frequency - not the band centre. At DM 26.76 that is
# 79 us later per MHz lower. From the 64-channel stowed passband at 32 Msps,
# LO 1413 MHz (data/pulsar_injection/wide32_1413_64ch.h5: 4.5 dB down at the
# bottom edge, ~1.5 dB down over the upper half; the Nyquist bin split
# between the two edges), weighted by S ~ f^-1.6: 1411.93 MHz, where a pulse
# arrives 84 us after it reaches 1413.000. An index of 0 to -2.5 moves it
# 0.05 MHz (5 us). The stamped time is the instant the pulse peak arrived
# there, so the label has to say 1411.93 - written as 1413 until this date,
# and the lines already in the .tim relabelled (the times themselves do not
# change). Re-measure if the passband changes. Any other band: its centre.
EFFECTIVE_FREQ_MHZ = {(1413.0, 32.0): 1411.93}


def toa_freq_mhz(freq_hz, bw_hz):
    """The frequency to write beside a TOA from a band centred on freq_hz,
    bw_hz wide: the measured effective frequency, else the centre."""
    key = (round(float(freq_hz) / 1e6, 3), round(float(bw_hz or 0.0) / 1e6, 3))
    return EFFECTIVE_FREQ_MHZ.get(key, float(freq_hz) / 1e6)


# ---------------------------------------------------------------------------
# template


def _circular_boxcar(x, width_frac):
    """Convolve a periodic profile with a boxcar `width_frac` of a period
    wide, exactly, via its transform (the sinc of the width)."""
    if width_frac <= 0:
        return x
    k = np.fft.rfftfreq(len(x), 1.0 / len(x))
    return np.fft.irfft(np.fft.rfft(x) * np.sinc(k * width_frac), n=len(x))


def dispersion_smear_s(freq_hz, bw_hz, dm=None):
    """The dispersion sweep across a band, seconds."""
    dm = PF.B0329["dm"] if dm is None else dm
    f_lo, f_hi = (freq_hz - bw_hz / 2) / 1e6, (freq_hz + bw_hz / 2) / 1e6
    return PF.K_DM_S * dm * (1.0 / f_lo ** 2 - 1.0 / f_hi ** 2)


def _smoothed_stokes(nbins, dt_s, bw_hz, freq_hz, period_s=None, keys="I"):
    """The EPN Stokes profiles as our fold would record them: main peak at
    phase 0.5, smoothed by one row, the band's dispersion sweep and one fold
    bin (each a boxcar), each less its median. Not normalised."""
    d = np.load(TEMPLATE_FILE)
    t_ms = d["t_ms"]
    P = period_s or PF.period_at(1790000000.0)
    m = nbins * 8
    ph = (np.arange(m) + 0.5) / m
    src_ph = 0.5 + t_ms / (1e3 * P)
    order = np.argsort(src_ph % 1.0)
    out = {}
    for k in keys:
        fine = np.interp(ph, (src_ph % 1.0)[order], d[k][order], period=1.0)
        for w in (dt_s / P, dispersion_smear_s(freq_hz, bw_hz) / P, 1.0 / nbins):
            fine = _circular_boxcar(fine, w)
        prof = fine.reshape(nbins, 8).mean(axis=1)
        out[k] = prof - np.median(prof)
    return out


def template(nbins=TOA_BINS, dt_s=1e-3, bw_hz=32e6, freq_hz=1413e6, period_s=None):
    """The EPN Stokes I profile as our fold would record it (_smoothed_stokes),
    baseline zero, peak one."""
    prof = _smoothed_stokes(nbins, dt_s, bw_hz, freq_hz, period_s)["I"]
    return prof / prof.max()


# ---------------------------------------------------------------------------
# the feed's polarisation (2026-12-09)
#
# The feed is linear (tools/pulsar_feed_polarisation.py) and the mount alt-az,
# so the feed turns against the sky with the pulsar's parallactic angle q and
# the profile we record is I + v V + x (Q cos 2q + U sin 2q) + y (-Q sin 2q +
# U cos 2q), not I: B0329+54's components are linearly polarised by different
# amounts. On 1224 h to 2026-12-09 that model took the stack's on-pulse chi2
# from 63.9/30 (I alone) to 50.2/27, 40.7/26 with a further 0.9 ms of blur,
# and the residual left no structure. A run or segment is fitted with the
# template averaged over its own minutes' angles, weighted by their signal.

FEED_POL_FILE = os.path.join(TOA_DIR, "feed_polarisation.json")
POL_SUFFIX = "_pol"


def feed_polarisation(for_timing=True):
    """The fitted feed response {v, x, y, sense, ...}, or None (then the
    templates are Stokes I alone). With `for_timing`, None also when the
    file says `use_for_timing: false` - as it does since 2026-12-09, when
    the archive re-timed with these templates came out worse than with
    Stokes I (nights chi2 80.1 against 73.9 for 64, segments 1.28 against
    1.20 a segment): the improvement in the stack's shape was mostly its
    night-averaged part, which timing does not see."""
    try:
        with open(FEED_POL_FILE) as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return None
    if not all(k in d for k in ("v", "x", "y")):
        return None
    if for_timing and not d.get("use_for_timing", False):
        return None
    return d


def parallactic_angle_deg(t_unix):
    """B0329+54's parallactic angle at the site, degrees east of north
    (tools/pulsar_feed_polarisation.parallactic_deg)."""
    from astropy.time import Time
    import astropy.units as u
    import observatory
    lat = math.radians(observatory.SITE_LAT_DEG)
    dec = math.radians(PF.B0329["dec_deg"])
    lst = Time(np.atleast_1d(np.asarray(t_unix, float)), format="unix").sidereal_time(
        "apparent", longitude=observatory.SITE_LON_DEG * u.deg).deg
    h = np.radians(lst - PF.B0329["ra_deg"])
    return np.degrees(np.arctan2(np.sin(h) * math.cos(lat),
                                 math.sin(lat) * math.cos(dec) - math.cos(lat) * math.sin(dec) * np.cos(h)))


def angle_terms(t_mid, signal, feed=None):
    """(<cos 2q>, <sin 2q>, sum of weights) over pieces at times t_mid,
    weighted by each piece's signal; None without a feed model."""
    feed = feed if feed is not None else feed_polarisation()
    if feed is None:
        return None
    w = np.clip(np.asarray(signal, float), 0.0, None)
    if not w.sum() > 0:
        return None
    q = np.radians(parallactic_angle_deg(t_mid)) * int(feed.get("sense", 1))
    return float(np.sum(w * np.cos(2 * q)) / w.sum()), float(np.sum(w * np.sin(2 * q)) / w.sum()), float(w.sum())


def pol_template(terms, nbins=TOA_BINS, dt_s=1e-3, bw_hz=32e6, freq_hz=1413e6, feed=None):
    """The template a span records: I + v V + x (Q c + U s) + y (-Q s + U c)
    with (c, s) its signal-weighted <cos 2q>, <sin 2q>, peak one. The
    phase axis is the I template's, main peak at 0.5, so a TOA means the
    same thing with either. Stokes I alone without terms or a feed model."""
    feed = feed if feed is not None else feed_polarisation()
    if terms is None or feed is None:
        return template(nbins, dt_s, bw_hz, freq_hz)
    c, s_ = terms[0], terms[1]
    st = _smoothed_stokes(nbins, dt_s, bw_hz, freq_hz, keys="IQUV")
    peak = st["I"].max()
    prof = (st["I"] + feed["v"] * st["V"] + feed["x"] * (c * st["Q"] + s_ * st["U"])
            + feed["y"] * (-s_ * st["Q"] + c * st["U"])) / peak
    return prof / prof.max()


# ---------------------------------------------------------------------------
# the fit


def fit_shift(profile, tmpl):
    """Fit profile = a + b * tmpl(phase - tau). Returns tau (cycles, in
    [-0.5, 0.5)), its error from the Fisher information, b, the matched S/N
    and the reduced chi-squared. Fourier domain: every harmonic but the mean,
    so tau is continuous rather than a bin; a 16x oversampled
    cross-correlation finds the peak, a bounded 1-d maximisation refines it."""
    from scipy.optimize import minimize_scalar
    p = np.asarray(profile, float)
    t = np.asarray(tmpl, float)
    n = len(p)
    Pk = np.fft.rfft(p)[1:]
    Tk = np.fft.rfft(t)[1:]
    k = np.arange(1, len(Pk) + 1)
    cross = Pk * np.conj(Tk)
    over = 16
    cc = np.fft.irfft(np.concatenate([[0.0], cross]), n=n * over)
    tau0 = np.argmax(cc) / (n * over)

    def neg(tau):
        return -np.sum((cross * np.exp(2j * np.pi * k * tau)).real)

    res = minimize_scalar(neg, bounds=(tau0 - 1.0 / (n * over), tau0 + 1.0 / (n * over)), method="bounded",
                          options={"xatol": 1e-9})
    tau = float(res.x)
    shift = np.exp(-2j * np.pi * k * tau)
    Ts = np.fft.irfft(np.concatenate([[np.fft.rfft(t)[0]], Tk * shift]), n=n)
    Ts0 = Ts - Ts.mean()
    b = float(np.sum((p - p.mean()) * Ts0) / np.sum(Ts0 ** 2))
    resid = (p - p.mean()) - b * Ts0
    sigma = float(np.sqrt(np.sum(resid ** 2) / (n - 3)))
    dT = np.fft.irfft(np.concatenate([[0.0], 2j * np.pi * k * Tk * shift]), n=n)   # d tmpl / d phase
    sigma_tau = float(sigma / (abs(b) * np.sqrt(np.sum(dT ** 2)))) if b != 0 else np.inf
    snr = float(b * np.sqrt(np.sum(Ts0 ** 2)) / sigma) if sigma > 0 else 0.0
    tau = (tau + 0.5) % 1.0 - 0.5
    return {"tau": tau, "sigma_tau": sigma_tau, "b": b, "snr": snr, "sigma_bin": sigma,
            "chi2_red": float(np.sum(resid ** 2) / (n - 3) / sigma ** 2) if sigma > 0 else np.nan}


# ---------------------------------------------------------------------------
# scintillation weights


SCINT_HALF_PIECES = 10     # neighbours each side whose amplitude sets a piece's weight (60 s pieces: +-10 min)
SCINT_MIN_SNR = 5.0        # below this run S/N there is nothing to estimate weights from: equal weights


def _neighbour_means(x, ok, half):
    """For each piece, the mean of x over the usable pieces within +-half,
    the piece itself left out, and how many there were."""
    n = len(x)
    xs = np.concatenate([[0.0], np.cumsum(np.where(ok, x, 0.0))])
    ns = np.concatenate([[0.0], np.cumsum(ok.astype(float))])
    i = np.arange(n)
    lo, hi = np.maximum(0, i - half), np.minimum(n, i + half + 1)
    tot = xs[hi] - xs[lo] - np.where(ok, x, 0.0)
    cnt = ns[hi] - ns[lo] - ok
    return np.where(cnt > 0, tot / np.maximum(cnt, 1), 0.0), cnt


def scintillation_weights(S, C, tmpl, half=SCINT_HALF_PIECES, min_snr=SCINT_MIN_SNR):
    """A factor per 60 s piece that turns the fold's noise weights into the
    optimal ones, signal over noise variance, while B0329+54 scintillates
    (2026-12-07). Applied as sum f_i S_i / sum f_i C_i; f is 1 on average.

    A piece's pulse amplitude is estimated from its NEIGHBOURS within +-half
    pieces, never from itself: weighting a piece by its own measured
    amplitude also weights up its noise where it happens to look like the
    pulse, and inflates the S/N: on 2026-12-06, against 600 scrambled-noise
    copies, own amplitude 1.76x the noise-weighted fold, past the 1.39x the
    scintillation allows at most; neighbours 1.30x. The neighbours' mean is then pulled toward the
    run's mean amplitude by k = v / (v + e^2), v the spread of the smoothed
    amplitude beyond its own noise and e^2 that noise, so the weights stay
    near equal where the neighbours measure little and follow the
    scintillation where they measure it well. Clipped at zero.

    Measured on twelve nights to 2026-12-06 with the noise from 200 copies
    of each run with every piece's residual rotated to a random phase: S/N
    1.01-1.48 times the noise-weighted fold (each ratio +-10%), median about
    1.2; +-20 pieces
    a little worse, +-1-2 noisier. On a run with no detection the weights
    are noise (12-01, S/N 2.6: 0.29x), so below `min_snr` they are all 1.

    Returns (f, info), info['applied'] False with a 'reason' when f is 1."""
    S = np.asarray(S, float); C = np.asarray(C, float)
    n, nb = S.shape
    ones = np.ones(n)
    ok = C.sum(axis=1) > 0
    if ok.sum() < 3:
        return ones, {"applied": False, "reason": "fewer than 3 pieces"}
    tot = S.sum(axis=0) / np.maximum(C.sum(axis=0), 1e-300)
    fit = fit_shift(tot, tmpl)
    if not fit["snr"] >= min_snr:
        return ones, {"applied": False, "reason": "run S/N %.1f below %.0f" % (fit["snr"], min_snr)}
    ts = _rotated(np.asarray(tmpl, float), fit["tau"])
    ts = ts - ts.mean()
    tt = float(np.dot(ts, ts))
    ph = (np.arange(nb) + 0.5) / nb
    off = np.abs((ph - 0.5 - fit["tau"] + 0.5) % 1.0 - 0.5) > 0.1
    P = np.where(C > 0, S / np.maximum(C, 1e-300), 0.0)
    P = P - np.median(P[:, off], axis=1)[:, None]
    sig = 1.4826 * np.median(np.abs(P[:, off]), axis=1)
    ok &= sig > 0
    amp = P @ ts / tt
    var_amp = np.where(ok, sig ** 2 / tt, 0.0)
    est, cnt = _neighbour_means(amp, ok, half)
    e2 = np.where(cnt > 0, _neighbour_means(var_amp, ok, half)[0] / np.maximum(cnt, 1), np.inf)
    w = np.where(ok, 1.0 / np.where(sig > 0, sig, 1.0) ** 2, 0.0)
    m = float(np.sum(w * amp) / np.sum(w))
    if not m > 0:
        return ones, {"applied": False, "reason": "mean amplitude not positive"}
    use = ok & np.isfinite(e2)
    v = max(float(np.var(est[use]) - np.mean(e2[use])), 0.0) if use.sum() > 1 else 0.0
    k = np.where(np.isfinite(e2), v / (v + e2), 0.0)
    f = np.where(ok, np.clip(m + k * (est - m), 0.0, None) / m, 0.0)
    return f, {"applied": True, "half_pieces": int(half), "shrink_median": float(np.median(k[ok])),
               "f_min": float(f[ok].min()), "f_max": float(f[ok].max())}


def weighted_sums(S, C, f):
    """The fold's sums with each piece scaled by its scintillation factor."""
    f = np.asarray(f, float)[:, None]
    return (f * S).sum(axis=0), (f * C).sum(axis=0)


# ---------------------------------------------------------------------------
# from a recording to TOAs


def span_profile(toa, t_a=None, t_b=None, weights=None):
    """The weighted fine profile of the 60 s pieces whose start lies in
    [t_a, t_b), and the time span they cover; `weights` are the run's
    scintillation factors (scintillation_weights), one per piece."""
    t0 = toa["sub_t0"]
    sel = np.ones(len(t0), bool)
    if t_a is not None:
        sel &= t0 >= t_a
    if t_b is not None:
        sel &= t0 < t_b
    f = np.ones(len(t0)) if weights is None else np.asarray(weights, float)
    S, C = weighted_sums(toa["S"][sel], toa["C"][sel], f[sel])
    prof = np.where(C > 0, S / np.maximum(C, 1e-300), 0.0)
    if not sel.any():
        return prof, None, None
    lo = max(float(t0[sel][0]), toa["t_first"])
    hi = min(float(t0[sel][-1]) + toa["sub_s"], toa["t_last"])
    return prof, lo, hi


def arrival_time(toa, tau, t_mid):
    """The topocentric UTC time (unix) of the pulse nearest `t_mid`: where the
    folding phase model reads n + 0.5 + tau - the template's zero at 0.5 plus
    the measured shift. Linear between the 60 s phase knots (1e-7 period)."""
    knots, phi = toa["knots"], toa["phi_k"]
    ph_mid = float(np.interp(t_mid, knots, phi))
    n = np.round(ph_mid - 0.5 - tau)
    return float(np.interp(n + 0.5 + tau, phi, knots))


def mjd_string(t_unix, decimals=13):
    """UTC MJD as text to `decimals` places, from astropy's two-part time -
    never via one float64 (whose MJD resolution is ~0.6 us)."""
    from astropy.time import Time
    t = Time(t_unix, format="unix", scale="utc")
    day = int(np.floor(t.mjd))
    frac = (t - Time(day, format="mjd", scale="utc")).to_value("day")
    if frac >= 1.0:
        day, frac = day + 1, frac - 1.0
    return "%d.%s" % (day, ("%.*f" % (decimals, frac)).split(".")[1])


def toas_for_recording(path, segments=1, tmpl=None, pulsar=None, analysis=None):
    """One TOA for the whole run and, with `segments` > 1, one per equal part.
    `analysis` is an (r, attrs) from analyse_file(..., toa_bins=TOA_BINS)
    already made - the plot's own fold - so the file is read once."""
    r, attrs = analysis if analysis is not None else PF.analyse_file(path, pulsar=pulsar, toa_bins=TOA_BINS)
    toa = r["toa"]
    tm = tmpl if tmpl is not None else template(TOA_BINS, toa["dt_s"], toa["bw_hz"] or 8e6, toa["freq_hz"])
    base = os.path.basename(path)
    pps = PF.pps_timed(attrs)
    spans = [(None, None, base)]
    if segments and segments > 1:
        edges = np.linspace(toa["t_first"], toa["t_last"], segments + 1)
        spans += [(edges[i], edges[i + 1], "%s_s%d" % (base, i)) for i in range(segments)]
    # one set of weights for the run; a segment takes its own pieces' share
    f, winfo = scintillation_weights(toa["S"], toa["C"], tm)
    # the feed's polarisation: each span's template from its own minutes'
    # parallactic angles, weighted by their signal in that fold - noise
    # weight times the scintillation estimate (times it again when weighted)
    feed = feed_polarisation() if tmpl is None else None
    t_mid = np.asarray(toa["sub_t0"], float) + 0.5 * float(toa["sub_s"])
    cw = np.asarray(toa["C"], float).mean(axis=1)
    sig_e = cw * f
    sig_w = cw * f * f
    t0 = np.asarray(toa["sub_t0"], float)

    def span_template(t_a, t_b, signal):
        if feed is None:
            return tm, None
        sel = np.ones(len(t0), bool)
        if t_a is not None:
            sel &= t0 >= t_a
        if t_b is not None:
            sel &= t0 < t_b
        terms = angle_terms(t_mid[sel], signal[sel], feed)
        if terms is None:
            return tm, None
        return pol_template(terms, TOA_BINS, toa["dt_s"], toa["bw_hz"] or 8e6, toa["freq_hz"], feed), terms
    out = []
    for t_a, t_b, name in spans:
        prof, lo, hi = span_profile(toa, t_a, t_b, weights=f)
        if lo is None:
            continue
        tm_w, terms_w = span_template(t_a, t_b, sig_w if winfo["applied"] else sig_e)
        fit = fit_shift(prof, tm_w)
        terms = terms_w
        weighted, why = bool(winfo["applied"]), ("" if winfo["applied"] else winfo["reason"])
        if weighted:
            tm_e, terms_e = span_template(t_a, t_b, sig_e)
            fit_e = fit_shift(span_profile(toa, t_a, t_b)[0], tm_e)
            fit, weighted, why = _choose_fit(fit, fit_e)
            terms = terms_w if weighted else terms_e
            snr_equal = fit_e["snr"]
        else:
            snr_equal = fit["snr"]
        t_toa = arrival_time(toa, fit["tau"], 0.5 * (lo + hi))
        out.append({
            "name": name, "recording": base, "t_unix": t_toa, "mjd": mjd_string(t_toa),
            "err_us": fit["sigma_tau"] * toa["p_mean"] * 1e6,
            "freq_mhz": toa_freq_mhz(toa["freq_hz"], toa["bw_hz"]), "band_centre_mhz": toa["freq_hz"] / 1e6,
            "snr": fit["snr"], "tau": fit["tau"], "sigma_tau": fit["sigma_tau"], "chi2_red": fit["chi2_red"],
            "snr_equal": snr_equal, "scint_weighted": int(weighted), "unweighted_because": why,
            "tobs_s": hi - lo, "bw_mhz": (toa["bw_hz"] or 0.0) / 1e6, "pps": pps,
            "time_source": str(attrs.get("time_source", "host")),
            "time_marks_exact": int(attrs.get("time_marks_exact", 0)),
            "template": TEMPLATE_NAME + (POL_SUFFIX if terms else ""),
            "pol_cos2q": terms[0] if terms else None, "pol_sin2q": terms[1] if terms else None,
            "toa_bins": TOA_BINS, "phase_offset": PF.B0329["phase_offset"],
        })
    return out


def _stored_session(d):
    return str(d["session"]) if "session" in d.files else ""


def session_toa(session, tmpl=None):
    """One TOA for a pulsar-monitor session from every stored profile of that
    session, added at the absolute phase - so it needs the pieces' profiles
    cached first (cache_profile). None if none are stored. The TOA sits at
    the pieces' time-weighted middle; tobs is the recorded time, not the span."""
    import glob
    S = C = None
    SE = CE = None                     # the noise-weighted sums, for the equal-weight check
    pieces = []
    for store in sorted(glob.glob(os.path.join(PROFILE_CACHE_DIR, "*.npz"))):
        d = np.load(store)
        if _stored_session(d) != session or int(d["nbins"]) != TOA_BINS \
                or float(d["row_centre"]) != PF.ROW_CENTRE:
            continue
        weighted = "Sw" in d.files
        s_, c_ = (d["Sw"], d["Cw"]) if weighted else (d["S"], d["C"])
        shift = PF.B0329["phase_offset"] - float(d["phase_offset"])
        if shift:
            s_, c_ = _rotated(s_, shift), _rotated(c_, shift)
        S = s_ if S is None else S + s_
        C = c_ if C is None else C + c_
        se_, ce_ = d["S"], d["C"]
        if shift:
            se_, ce_ = _rotated(se_, shift), _rotated(ce_, shift)
        SE = se_ if SE is None else SE + se_
        CE = ce_ if CE is None else CE + ce_
        pps = int(d["pps"]) if "pps" in d.files else int(str(d["time_source"]) == "pps")
        pieces.append({"t0": float(d["t_first_unix"]), "t1": float(d["t_last_unix"]), "weighted": weighted,
                       "terms_w": d["pol_terms_w"] if "pol_terms_w" in d.files else None,
                       "terms_e": d["pol_terms_e"] if "pol_terms_e" in d.files else None,
                       "freq_hz": float(d["freq_hz"]), "bw_hz": float(d["bw_hz"]),
                       "dt_s": float(d["dt_s"]), "pps": pps,
                       "exact": int(d["time_marks_exact"]) if "time_marks_exact" in d.files else 0})
    if not pieces:
        return None
    prof = np.where(C > 0, S / np.maximum(C, 1e-300), 0.0)
    first = pieces[0]
    tm = tmpl if tmpl is not None else template(TOA_BINS, first["dt_s"], first["bw_hz"] or 8e6, first["freq_hz"])
    feed = feed_polarisation() if tmpl is None else None

    def session_terms(key):
        """The pieces' angle terms combined by their signal weights; None
        if any piece lacks them."""
        ts_ = [p[key] for p in pieces]
        if feed is None or any(t is None or not np.all(np.isfinite(t)) for t in ts_):
            return None
        w = np.array([t[2] for t in ts_])
        return (float(np.sum(w * [t[0] for t in ts_]) / w.sum()),
                float(np.sum(w * [t[1] for t in ts_]) / w.sum()), float(w.sum()))
    terms_w, terms_e = session_terms("terms_w"), session_terms("terms_e")
    tm_w = pol_template(terms_w, TOA_BINS, first["dt_s"], first["bw_hz"] or 8e6, first["freq_hz"], feed) if terms_w else tm
    tm_e = pol_template(terms_e, TOA_BINS, first["dt_s"], first["bw_hz"] or 8e6, first["freq_hz"], feed) if terms_e else tm
    fit = fit_shift(prof, tm_w)
    fit_e = fit_shift(np.where(CE > 0, SE / np.maximum(CE, 1e-300), 0.0), tm_e)
    weighted, why = all(p["weighted"] for p in pieces), ""
    if weighted:
        fit, weighted, why = _choose_fit(fit, fit_e)
    else:
        fit, why = fit_e, "a piece stored without weighted sums"
    terms = terms_w if weighted else terms_e
    dur = np.array([p["t1"] - p["t0"] for p in pieces])
    mids = np.array([0.5 * (p["t0"] + p["t1"]) for p in pieces])
    t_mid = float(np.sum(dur * mids) / np.sum(dur)) if dur.sum() > 0 else float(mids[0])
    knots = t_mid + np.arange(-600.0, 601.0, 60.0)
    phi_k, p_mean = PF.absolute_phase(knots, PF.B0329, first["freq_hz"])
    t_toa = arrival_time({"knots": knots, "phi_k": phi_k}, fit["tau"], t_mid)
    name = SESSION_PREFIX + session
    return {
        "name": name, "recording": name, "session": session, "pieces": len(pieces),
        "t_unix": t_toa, "mjd": mjd_string(t_toa),
        "err_us": fit["sigma_tau"] * p_mean * 1e6,
        "freq_mhz": toa_freq_mhz(first["freq_hz"], first["bw_hz"]), "band_centre_mhz": first["freq_hz"] / 1e6,
        "snr": fit["snr"], "tau": fit["tau"], "sigma_tau": fit["sigma_tau"], "chi2_red": fit["chi2_red"],
        "tobs_s": float(dur.sum()), "bw_mhz": first["bw_hz"] / 1e6,
        "pps": int(all(p["pps"] for p in pieces)),
        "snr_equal": fit_e["snr"], "scint_weighted": int(weighted), "unweighted_because": why,
        "time_source": "pps" if all(p["pps"] for p in pieces) else "host",
        "time_marks_exact": int(all(p["exact"] for p in pieces)),
        "template": TEMPLATE_NAME + (POL_SUFFIX if terms else ""), "pol_cos2q": terms[0] if terms else None,
        "pol_sin2q": terms[1] if terms else None, "toa_bins": TOA_BINS, "phase_offset": PF.B0329["phase_offset"],
    }


def timing_toas(path, analysis, segments=4):
    """The TOAs a recording contributes: its own run and segments, and - for a
    piece of a pulsar-monitor session - the run renamed as a piece (a check)
    and the whole session's TOA recomputed with this piece in. Cache the
    recording's profile (cache_profile) before calling."""
    r, attrs = analysis
    toas = toas_for_recording(path, segments=segments, analysis=analysis)
    session = str(attrs.get("pulsar_session", "") or "")
    if not session:
        return toas
    base = os.path.basename(path)
    for t in toas:
        if t["name"] == base:
            t["name"] = base + PIECE_SUFFIX
    whole = session_toa(session)
    if whole is not None:
        toas.append(whole)
    return toas


# ---------------------------------------------------------------------------
# the .tim file


def tim_line(t):
    """One tempo2-format TOA line. The flags say what a fit needs to select
    or weight by: -pps 0 is a host-clock TOA (few ms of clock error)."""
    return ("%s %.6f %s %.3f %s -pps %d -snr %.1f -tobs %.0f -bw %.1f -be b200 -fe sawbird -tmpl %s -sw %d"
            % (t["name"], t["freq_mhz"], t["mjd"], t["err_us"], SITE_CODE, t["pps"], t["snr"],
               t["tobs_s"], t["bw_mhz"], t["template"], int(t.get("scint_weighted", 0))))


def segment_file(tim_file=TIM_FILE):
    """Where a .tim file's segments go: b0329.tim -> b0329_segments.tim."""
    root, ext = os.path.splitext(tim_file)
    return root + "_segments" + ext


SEGMENT_HEADER = ("C Segments of runs and sessions whose whole TOA is in %s. The same data again:\n"
                  "C a within-run check, never to be fitted together with that file.\n")


def _read_tim(path):
    lines = {}
    if os.path.exists(path):
        for ln in open(path):
            ln = ln.strip()
            if ln and not ln.startswith(("FORMAT", "C ", "#", "MODE")):
                name = ln.split()[0]
                if name.startswith(LEGACY_SESSION_PREFIX):
                    new = SESSION_PREFIX + name[len(LEGACY_SESSION_PREFIX):]
                    ln = new + ln[len(name):]
                    name = new
                lines[name] = ln
    return lines


def _write_lines(path, lines, header=""):
    body = sorted(lines.values(), key=lambda ln: float(ln.split()[2]))
    with open(path, "w") as fh:
        fh.write("FORMAT 1\n" + header)
        fh.write("".join(ln + "\n" for ln in body))


def write_tim(toas, tim_file=TIM_FILE):
    """Add or replace these TOAs (by name), sorted by time: whole-run TOAs in
    `tim_file`, segments (`<recording>_sN`) in its segment_file(). Rerunning
    a recording replaces its lines rather than duplicating them, and a
    segment line found in the main file - one written before the split - is
    moved across."""
    os.makedirs(os.path.dirname(tim_file), exist_ok=True)
    seg_file = segment_file(tim_file)
    lines = {**_read_tim(tim_file), **_read_tim(seg_file)}
    for t in toas:
        lines[t["name"]] = tim_line(t)
    whole = {k: v for k, v in lines.items() if not SEGMENT_NAME.search(k)}
    segs = {k: v for k, v in lines.items() if SEGMENT_NAME.search(k)}
    _write_lines(tim_file, whole)
    if segs or os.path.exists(seg_file):
        _write_lines(seg_file, segs, SEGMENT_HEADER % os.path.basename(tim_file))
    for t in toas:
        with open(os.path.join(os.path.dirname(tim_file), t["name"] + ".json"), "w") as fh:
            json.dump(t, fh, indent=1)
    return tim_file


def write_par(par_file=PAR_FILE, pulsar=None):
    """The par file the timing program starts from: the same ephemeris
    `absolute_phase` folds with."""
    p = pulsar or PF.B0329

    def sexa(v, hours):
        v = v / 15.0 if hours else v
        sign = "-" if v < 0 else ("+" if not hours else "")
        v = abs(v)
        d = int(v); m = int((v - d) * 60); s = (v - d - m / 60.0) * 3600
        return "%s%02d:%02d:%09.6f" % (sign, d, m, s)

    os.makedirs(os.path.dirname(par_file), exist_ok=True)
    with open(par_file, "w") as fh:
        fh.write("PSRJ           J0332+5434\n")
        fh.write("RAJ            %s\n" % sexa(p["ra_deg"], True))
        fh.write("DECJ           %s\n" % sexa(p["dec_deg"], False))
        fh.write("PMRA           %.2f\nPMDEC          %.2f\nPOSEPOCH       %.1f\n"
                 % (p["pmra_mas_yr"], p["pmdec_mas_yr"], p["posepoch_mjd"]))
        fh.write("F0             %.12f 1\nF1             %.6e\nF2             %.2e\n" % (p["f0"], p["f1"], p["f2"]))
        fh.write("PEPOCH         %.1f\nDM             %.4f\n" % (p["pepoch_mjd"], p["dm"]))
        fh.write("UNITS          TDB\nEPHEM          DE421\nCLK            TT(TAI)\n")
        # A TOA timed by the host's NTP clock (-pps 0) carries its few ms of
        # clock error besides the fit's statistical one: added in quadrature.
        fh.write("EQUAD -pps 0 %.1f\n" % HOST_CLOCK_EQUAD_US)
    return par_file


# ---------------------------------------------------------------------------
# every run's fold, added up; the timing fit


def in_observations(path):
    """Only the observatory's own recordings feed the .tim and the stacked
    profile - never a test's temporary file."""
    return os.path.dirname(os.path.realpath(path)) == os.path.realpath(OBS_DIR)


def cache_profile(path, toa, attrs=None):
    """Store a recording's whole-run fine fold - weighted sums at the absolute
    phase - with what it is, so the profile stands on its own when the
    recording is gone: the stack is built from these, not from the files."""
    os.makedirs(PROFILE_CACHE_DIR, exist_ok=True)
    out = os.path.join(PROFILE_CACHE_DIR, os.path.splitext(os.path.basename(path))[0] + ".npz")
    a = attrs or {}
    # The calibration the recording was made under, so the stack can put each
    # run on its own scale: recorded in the file from 2026-09-30, else the
    # one in force when the profile is stored (right for every earlier run,
    # all made under the 09-25 calibration). NaN when there is none.
    cal = a if "cal_t_sys_k" in a else PF.calibration_in_force()
    # Sw, Cw: the same sums with the scintillation weights, for the TOA and
    # the stack's S/N; S, C stay noise-weighted, for the flux density, which
    # a brightness weighting would bias high.
    tm = template(TOA_BINS, toa["dt_s"], toa["bw_hz"] or 8e6, toa["freq_hz"])
    f, winfo = scintillation_weights(toa["S"], toa["C"], tm)
    Sw, Cw = weighted_sums(toa["S"], toa["C"], f)
    # The even and odd 60 s pieces kept apart, noise-weighted and weighted:
    # the stack weights each half of a night by the other half's brightness
    # (night_weights), which needs them separately.
    halves = [np.arange(len(f)) % 2 == h for h in (0, 1)]
    S_half = np.array([toa["S"][m].sum(axis=0) for m in halves])
    C_half = np.array([toa["C"][m].sum(axis=0) for m in halves])
    Sw_half = np.array([weighted_sums(toa["S"][m], toa["C"][m], f[m])[0] for m in halves])
    Cw_half = np.array([weighted_sums(toa["S"][m], toa["C"][m], f[m])[1] for m in halves])
    # the angle terms of each fold, so a session's template can be built
    # from its pieces (pol_template): NaN without a feed model
    t_mid = np.asarray(toa["sub_t0"], float) + 0.5 * float(toa["sub_s"])
    cw = np.asarray(toa["C"], float).mean(axis=1)
    feed = feed_polarisation()
    te = angle_terms(t_mid, cw * f, feed) if feed else None
    tw = angle_terms(t_mid, cw * f * (f if winfo["applied"] else 1.0), feed) if feed else None
    nan3 = (float("nan"),) * 3
    np.savez(out, S=toa["S"].sum(axis=0), C=toa["C"].sum(axis=0), Sw=Sw, Cw=Cw,
             pol_terms_e=np.array(te or nan3), pol_terms_w=np.array(tw or nan3),
             S_half=S_half, C_half=C_half, Sw_half=Sw_half, Cw_half=Cw_half,
             scint_weighted=int(winfo["applied"]), hours=(toa["t_last"] - toa["t_first"]) / 3600.0,
             phase_offset=PF.B0329["phase_offset"], row_centre=PF.ROW_CENTRE, nbins=TOA_BINS,
             recording=os.path.basename(path), t_first_unix=toa["t_first"], t_last_unix=toa["t_last"],
             freq_hz=toa["freq_hz"], bw_hz=toa["bw_hz"] or 0.0, dt_s=toa["dt_s"],
             time_source=str(a.get("time_source", "host")), obs_name=str(a.get("obs_name", "")),
             session=str(a.get("pulsar_session", "") or ""),
             pps=PF.pps_timed(a),
             time_marks_exact=int(a.get("time_marks_exact", 0)),
             cal_t_sys_k=float(cal.get("cal_t_sys_k", float("nan"))),
             cal_effective_area_m2=float(cal.get("cal_effective_area_m2", float("nan"))),
             cal_recorded=int("cal_t_sys_k" in a))
    save_subprofiles(path, toa, a, f)
    return out


# ---------------------------------------------------------------------------
# the 60 s pieces, kept for profile-shape work (mode changes)

SUBPROFILE_DIR = os.path.join(HERE, "data", "pulsar_subprofiles")   # not in git: ~2 MB a night
SUBPROFILE_BINS = 256              # 2.8 ms: the pulse's components are 5-20 ms apart


def _subprofile_path(path):
    return os.path.join(SUBPROFILE_DIR, os.path.splitext(os.path.basename(path))[0] + ".npz")


def save_subprofiles(path, toa, attrs=None, f=None):
    """Keep a recording's 60 s pieces at SUBPROFILE_BINS (2026-12-07): the
    stored profiles hold only whole-run sums, and a search for B0329+54's
    mode changes needs the profile block by block. Noise-weighted sums S, C
    per piece (float32), the scintillation factors f, the times and the
    phase convention. Written atomically."""
    a = attrs or {}
    S = np.asarray(toa["S"], float); C = np.asarray(toa["C"], float)
    g = S.shape[1] // SUBPROFILE_BINS
    S = S.reshape(len(S), SUBPROFILE_BINS, g).sum(axis=2)
    C = C.reshape(len(C), SUBPROFILE_BINS, g).sum(axis=2)
    os.makedirs(SUBPROFILE_DIR, exist_ok=True)
    out = _subprofile_path(path)
    tmp = out + ".tmp.npz"
    np.savez(tmp, S=S.astype(np.float32), C=C.astype(np.float32),
             f=np.ones(len(S)) if f is None else np.asarray(f, float),
             sub_t0=np.asarray(toa["sub_t0"], float), sub_s=float(toa["sub_s"]),
             t_first_unix=float(toa["t_first"]), t_last_unix=float(toa["t_last"]),
             phase_offset=PF.B0329["phase_offset"], row_centre=PF.ROW_CENTRE, nbins=SUBPROFILE_BINS,
             recording=os.path.basename(path), session=str(a.get("pulsar_session", "") or ""),
             freq_hz=float(toa["freq_hz"]), bw_hz=float(toa["bw_hz"] or 0.0), dt_s=float(toa["dt_s"]),
             pps=PF.pps_timed(a))
    os.replace(tmp, out)
    return out


def subprofiles_current(path):
    """True if the recording's pieces are stored, newer than it, and on
    today's phase convention."""
    out = _subprofile_path(path)
    if not os.path.exists(out) or os.path.getmtime(out) < os.path.getmtime(path):
        return False
    try:
        d = np.load(out)
        return float(d["phase_offset"]) == PF.B0329["phase_offset"] and float(d["row_centre"]) == PF.ROW_CENTRE
    except (OSError, ValueError, KeyError):
        return False


def backfill_subprofiles(until_unix, min_minutes=10.0, obs_dir=None, fold=None):
    """Store the pieces of every recording that lacks them, oldest first,
    starting none after `until_unix`. Yields one line per recording. `fold`
    is analyse_file, replaceable in tests."""
    import glob
    import h5py
    fold = fold or (lambda p: PF.analyse_file(p, toa_bins=TOA_BINS))
    for path in sorted(glob.glob(os.path.join(obs_dir or OBS_DIR, "*_pulsar.h5"))):
        if subprofiles_current(path):
            continue
        try:
            with h5py.File(path, "r", swmr=True) as hf:
                minutes = hf["power"].shape[0] * float(hf.attrs.get("dt_s", 1e-3)) / 60.0
        except Exception as exc:                          # noqa: BLE001 - one unreadable file is skipped
            yield "skipped %s: %s" % (os.path.basename(path), exc)
            continue
        if minutes < min_minutes:
            continue
        if time.time() >= until_unix:
            yield "stopped before %s: past the deadline" % os.path.basename(path)
            return
        r, attrs = fold(path)
        toa = r["toa"]
        tm = template(TOA_BINS, toa["dt_s"], toa["bw_hz"] or 8e6, toa["freq_hz"])
        f, _ = scintillation_weights(toa["S"], toa["C"], tm)
        save_subprofiles(path, toa, attrs, f)
        yield "stored %s (%d pieces)" % (os.path.basename(path), len(toa["S"]))


def _store_path(path):
    return os.path.join(PROFILE_CACHE_DIR, os.path.splitext(os.path.basename(path))[0] + ".npz")


def _cache_valid(cache, path):
    """A stored profile is current if it exists, was made after the recording
    last changed, and on today's phase convention and binning."""
    if not os.path.exists(cache) or os.path.getmtime(cache) < os.path.getmtime(path):
        return False
    d = np.load(cache)
    return (float(d["phase_offset"]) == PF.B0329["phase_offset"] and float(d["row_centre"]) == PF.ROW_CENTRE
            and int(d["nbins"]) == TOA_BINS)


def _rotated_rows(x, dphase):
    """_rotated applied to each row of a (rows, bins) array."""
    return np.array([_rotated(r, dphase) for r in np.asarray(x, float)])


def _rotated(x, dphase):
    """A periodic profile moved later by `dphase` of a period, continuously."""
    k = np.arange(len(x) // 2 + 1)
    return np.fft.irfft(np.fft.rfft(x) * np.exp(-2j * np.pi * k * dphase), n=len(x))


# The stack's drift alignment: nights that may anchor the line, and the
# least span of time it must cover before it is trusted.
DRIFT_MIN_NIGHTS = 3
DRIFT_MIN_SPAN_DAYS = 7.0
DRIFT_MIN_HOURS = 1.0


def _store_mid_unix(d, store):
    """A stored profile's mid-time: its own stamps, else the recording's
    name plus half its length; None when neither is there."""
    import calendar
    if "t_first_unix" in d.files and "t_last_unix" in d.files:
        return 0.5 * (float(d["t_first_unix"]) + float(d["t_last_unix"]))
    m = re.match(r"(\d{8}_\d{6})_pulsar", os.path.basename(store))
    if not m:
        return None
    t0 = calendar.timegm(time.strptime(m.group(1), "%Y%m%d_%H%M%S"))
    return t0 + float(d["hours"]) * 1800.0


def stack_drift(nights):
    """The pulse's drift in phase from night to night, as a straight line
    fitted to each night's own template shift (weighted 1/sigma^2): the hard-
    wired ephemeris is not exact, and by 2026-11-04 the nights sat 7 ms
    apart, which smeared the stack from the template's 8.4 ms half-max width
    to 11.2. `nights` is [(t_mid_unix, profile, template, hours)]. Returns
    (slope cycles/day, t_ref_unix, n used), or None when too few nights or
    too short a span to trust a line. A line rather than a quadratic: the
    curvature is not detected (0.38 against 0.40 ms rms), and two parameters
    over dozens of nights barely align a night on its own noise."""
    t, y, w = [], [], []
    for tmid, prof, tm, hours in nights:
        if tmid is None or hours < DRIFT_MIN_HOURS:
            continue
        f = fit_shift(prof, tm)
        if not (f["snr"] >= MIN_TOA_SNR and f["sigma_tau"] > 0):
            continue
        t.append(tmid / 86400.0); y.append(f["tau"]); w.append(1.0 / f["sigma_tau"] ** 2)
    if len(t) < DRIFT_MIN_NIGHTS or max(t) - min(t) < DRIFT_MIN_SPAN_DAYS:
        return None
    t, y, w = np.array(t), np.array(y), np.array(w)
    y = np.unwrap(y * 2 * np.pi) / (2 * np.pi)        # a night across the +-0.5 wrap
    slope, _ = np.polyfit(t - t.min(), y, 1, w=np.sqrt(w))
    return float(slope), float(t.min() * 86400.0), len(t)


def timing_alignment(timing):
    """From a PINT fit (`timing_fit`'s dict), a function giving the phase by
    which to move a night so it sits where the fitted model and its own
    residual put it, or None when the fit has no model. A night folded on the
    hard-wired ephemeris lands at that ephemeris's phase less the fitted
    model's, plus its residual; both are taken out. Anchored on the model at
    the first whole-run TOA, so the stack keeps that night's absolute phase.
    The function takes (TOA name, mid-time MJD) and returns cycles; a night
    with no TOA in the fit (below S/N 6, or too short) gets the model alone."""
    if not timing or "error" in timing or not all(k in timing for k in ("F0", "F1", "pepoch")):
        return None
    c = PF.B0329
    f0p, f1p, pep = float(timing["F0"]), float(timing["F1"]), float(timing["pepoch"])
    dtc = (pep - c["pepoch_mjd"]) * 86400.0
    f0c = c["f0"] + c["f1"] * dtc + 0.5 * c.get("f2", 0.0) * dtc ** 2
    f1c = c["f1"] + c.get("f2", 0.0) * dtc
    resid = {n: (m, r * 1e-6) for n, m, r, w in zip(timing.get("names", []), timing.get("mjd", []),
                                                    timing.get("resid_us", []), timing.get("whole", [])) if w}

    def model(mjd):
        x = (mjd - pep) * 86400.0
        return (f0c - f0p) * x + 0.5 * (f1c - f1p) * x * x
    if not resid:
        return None
    ref = model(min(m for m, _ in resid.values()))

    def back(name, mjd):
        if name in resid:
            mjd, r = resid[name]
            return -(model(mjd) - ref + r * f0p)
        return -(model(mjd) - ref)
    back.n_resid = len(resid)
    back.P, back.Pdot = 1.0 / f0p, -f1p / f0p ** 2
    return back


def _toa_name(d, store):
    """The whole-run TOA a stored profile belongs to: its pulsar-monitor
    session's, else its recording's."""
    sess = str(d["session"]) if "session" in d.files else ""
    if sess:
        return "session_" + sess
    rec = str(d["recording"]) if "recording" in d.files else ""
    return rec or os.path.basename(store)[:-4] + ".h5"


def night_weights(S_half, C_half, tmpl):
    """Weights for the halves of each night in the stack, from the OTHER
    half's brightness (2026-12-07). S_half, C_half: (nights, 2, bins), the
    even and odd 60 s pieces' noise-weighted sums, already at the stack's
    phase. A night's brightness is the template amplitude of one half; the
    even half is weighted by the odd half's and the odd by the even's.
    Scintillation changes over tens of minutes, so interleaved minutes see
    the same brightness, while their noise is independent: a weight never
    follows the noise it multiplies, so the stack's S/N is not inflated, and
    it needs no assumption that brightness carries from night to night.
    Each amplitude is pulled toward the mean of all halves by k = v/(v+e^2)
    as in scintillation_weights, and clipped at zero. Returns (g, info), g
    (nights, 2) with mean 1 over the halves that have data."""
    S_half = np.asarray(S_half, float); C_half = np.asarray(C_half, float)
    n = S_half.shape[0]
    g = np.ones((n, 2))
    P = np.where(C_half > 0, S_half / np.maximum(C_half, 1e-300), 0.0)
    tot = S_half.sum(axis=(0, 1)) / np.maximum(C_half.sum(axis=(0, 1)), 1e-300)
    fit = fit_shift(tot, tmpl)
    if not fit["snr"] >= SCINT_MIN_SNR or n < 2:
        return g, {"applied": False, "reason": "stack S/N %.1f or %d nights" % (fit["snr"], n)}
    ts = _rotated(np.asarray(tmpl, float), fit["tau"]); ts = ts - ts.mean(); tt = float(np.dot(ts, ts))
    nb = S_half.shape[2]
    ph = (np.arange(nb) + 0.5) / nb
    off = np.abs((ph - 0.5 - fit["tau"] + 0.5) % 1.0 - 0.5) > 0.1
    P = P - np.median(P[:, :, off], axis=2)[:, :, None]
    sig = 1.4826 * np.median(np.abs(P[:, :, off]), axis=2)
    ok = (C_half.sum(axis=2) > 0) & (sig > 0)
    amp = np.einsum("nhb,b->nh", P, ts) / tt
    e2 = np.where(ok, sig ** 2 / tt, np.inf)
    w = np.where(ok, 1.0 / np.where(ok, e2, 1.0), 0.0)
    m = float(np.sum(w * amp) / np.sum(w))
    if not m > 0:
        return g, {"applied": False, "reason": "mean amplitude not positive"}
    v = max(float(np.var(amp[ok]) - np.mean(e2[ok])), 0.0)
    k = np.where(ok, v / (v + e2), 0.0)
    a_hat = np.clip(m + k * (amp - m), 0.0, None) / m
    g = np.where(ok[:, ::-1], a_hat[:, ::-1], 0.0)      # each half by the other half's estimate
    g = np.where(ok, g, 0.0)
    if g[ok].mean() > 0:
        g = g / g[ok].mean()
    return g, {"applied": True, "nights": int(n), "g_min": float(g[ok].min()), "g_max": float(g[ok].max())}


def accumulated_profile(fold_missing=True, calibrated=False, timing=None):
    """Every stored profile, summed with its own noise weights (the
    per-second 1/sigma^2 the fold applied, so a noisier 8 MHz run counts
    for less). Recordings on disk whose profile is missing or stale are
    folded first if `fold_missing`; a profile whose recording is gone still
    counts. One made under another phase_offset is rotated to today's."""
    import glob
    for path in sorted(glob.glob(os.path.join(OBS_DIR, "*_pulsar.h5"))):
        if not _cache_valid(_store_path(path), path) and fold_missing:
            try:
                r, attrs = PF.analyse_file(path, toa_bins=TOA_BINS)
            except Exception:                            # noqa: BLE001 - an unreadable file is skipped
                continue
            cache_profile(path, r["toa"], attrs)
    nights = []
    for store in sorted(glob.glob(os.path.join(PROFILE_CACHE_DIR, "*.npz"))):
        d = np.load(store)
        if int(d["nbins"]) != TOA_BINS or float(d["row_centre"]) != PF.ROW_CENTRE:
            continue
        s_, c_ = d["S"], d["C"]
        shift = PF.B0329["phase_offset"] - float(d["phase_offset"])
        if shift:
            s_, c_ = _rotated(s_, shift), _rotated(c_, shift)
        nights.append((store, d, s_, c_, _store_mid_unix(d, store)))

    def _tm(d):
        f = lambda k, v: float(d[k]) if k in d.files and float(d[k]) > 0 else v
        return template(TOA_BINS, f("dt_s", PF.DT_S), f("bw_hz", 8e6), f("freq_hz", 1413e6))
    # The nights are lined up on the timing fit - its P and Pdot, and each
    # night's own residual - when one is given; without it (no PINT, too
    # few TOAs) on a straight line through their phases, anchored at the
    # first that fixes it. Either way the stack keeps the first detection's
    # absolute phase.
    align = timing_alignment(timing)
    drift = None if align else stack_drift(
        [(tm_, np.where(c_ > 0, s_ / np.maximum(c_, 1e-300), 0.0), _tm(d), float(d["hours"]))
         for _, d, s_, c_, tm_ in nights])
    S = np.zeros(TOA_BINS); C = np.zeros(TOA_BINS); hours = 0.0; used = []
    SW = np.zeros(TOA_BINS); CW = np.zeros(TOA_BINS)
    halves = []                  # nights stored with their even/odd halves
    SK = np.zeros(TOA_BINS); SJ = np.zeros(TOA_BINS); TC = 0.0; CT = 0.0; all_cal = True
    now = PF.calibration_in_force() if calibrated else {}
    for store, d, s_, c_, tmid in nights:
        back = 0.0
        if align and tmid is not None:
            back = align(_toa_name(d, store), tmid / 86400.0 + 40587.0)
        elif drift is not None and tmid is not None:
            back = -drift[0] * (tmid - drift[1]) / 86400.0
        sw_, cw_ = (d["Sw"], d["Cw"]) if "Sw" in d.files else (d["S"], d["C"])
        shift = PF.B0329["phase_offset"] - float(d["phase_offset"])
        if shift:
            sw_, cw_ = _rotated(sw_, shift), _rotated(cw_, shift)
        if back:
            s_, c_ = _rotated(s_, back), _rotated(c_, back)
            sw_, cw_ = _rotated(sw_, back), _rotated(cw_, back)
        if "S_half" in d.files:
            hs, hc = d["S_half"], d["C_half"]
            hsw, hcw = d["Sw_half"], d["Cw_half"]
            if shift:
                hs, hc = _rotated_rows(hs, shift), _rotated_rows(hc, shift)
                hsw, hcw = _rotated_rows(hsw, shift), _rotated_rows(hcw, shift)
            if back:
                hs, hc = _rotated_rows(hs, back), _rotated_rows(hc, back)
                hsw, hcw = _rotated_rows(hsw, back), _rotated_rows(hcw, back)
            halves.append((hs, hc, hsw, hcw))
        else:
            SW += sw_; CW += cw_
        S += s_; C += c_; hours += float(d["hours"]); used.append(os.path.basename(store)[:-4])
        if calibrated:
            # this run's own calibration, else the one in force now
            t = float(d["cal_t_sys_k"]) if "cal_t_sys_k" in d.files else float("nan")
            ae = float(d["cal_effective_area_m2"]) if "cal_effective_area_m2" in d.files else float("nan")
            if not (math.isfinite(t) and math.isfinite(ae)):
                t, ae = now.get("cal_t_sys_k", float("nan")), now.get("cal_effective_area_m2", float("nan"))
            if math.isfinite(t) and math.isfinite(ae):
                SK += t * s_; SJ += t / (ae / (2 * PF.BOLTZMANN) * 1e-26) * s_
                TC += t * float(c_.sum()); CT += float(c_.sum())
            else:
                all_cal = False
    prof = np.where(C > 0, S / np.maximum(C, 1e-300), 0.0)
    # Nights with halves: each half weighted by the other half's brightness
    # (night_weights); a night stored without them counts at weight one.
    nw = {"applied": False, "reason": "no night stored with halves"}
    if halves:
        g, nw = night_weights([h[0] for h in halves], [h[1] for h in halves], template(TOA_BINS))
        for (hs, hc, hsw, hcw), gn in zip(halves, g):
            SW += gn[0] * hsw[0] + gn[1] * hsw[1]
            CW += gn[0] * hcw[0] + gn[1] * hcw[1]
        nw["with_halves"] = len(halves)
    prof_w = np.where(CW > 0, SW / np.maximum(CW, 1e-300), 0.0)
    if not calibrated:
        return prof, hours, used
    # Weighted sums of each run converted first, with the same weights: the
    # stack in kelvin and in janskys even when runs differ in T_sys or A_e.
    ok = all_cal and CT > 0
    aligned = ({"method": "timing", "P": align.P, "Pdot": align.Pdot, "n_resid": align.n_resid} if align
               else {"method": "drift", "slope": drift[0], "t_ref": drift[1], "n": drift[2]} if drift
               else None)
    return {"profile": prof, "profile_weighted": prof_w, "night_weights": nw, "hours": hours, "used": used,
            "drift": drift, "aligned": aligned,
            "kelvin": np.where(C > 0, SK / np.maximum(C, 1e-300), 0.0) if ok else None,
            "jansky": np.where(C > 0, SJ / np.maximum(C, 1e-300), 0.0) if ok else None,
            "t_sys_mean_k": TC / CT if ok else None}


def timing_fit(tim_file=TIM_FILE, par_file=PAR_FILE, timeout_s=600):
    """PINT on the whole-run TOAs in `tim_file`, with the segments from its
    segment_file() given residuals under the same model but never fitted:
    F0 free from three runs, F1 free once they span three weeks;
    otherwise residuals only. Returns pint_tools' dict, or {'error': ...}."""
    import subprocess
    import observatory
    if not os.path.exists(PINT_PY):
        return {"error": "no PINT environment"}
    if not os.path.exists(tim_file):
        return {"error": "no TOAs yet"}
    write_par(par_file)
    cmd = [PINT_PY, os.path.join(HERE, "pint_tools.py"), "fit", par_file, tim_file,
           str(observatory.SITE_LAT_DEG), str(observatory.SITE_LON_DEG), str(observatory.SITE_HEIGHT_M),
           segment_file(tim_file)]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
        return json.loads(out.stdout.strip().splitlines()[-1])
    except Exception as exc:                             # noqa: BLE001
        return {"error": "PINT: %s" % exc}


def main():
    import argparse
    ap = argparse.ArgumentParser(description="TOAs for B0329+54 from a pulsar-mode recording")
    ap.add_argument("recording", nargs="?")
    ap.add_argument("--segments", type=int, default=1)
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--backfill-subprofiles", action="store_true",
                    help="store the 60 s pieces of every recording lacking them, then exit")
    ap.add_argument("--until", type=float, default=None, help="with --backfill-subprofiles: unix time to stop by")
    a = ap.parse_args()
    if a.backfill_subprofiles:
        for line in backfill_subprofiles(a.until if a.until is not None else time.time() + 3600.0):
            print(line, flush=True)
        return
    if not a.recording:
        ap.error("a recording is needed")
    analysis = PF.analyse_file(a.recording, toa_bins=TOA_BINS)
    if in_observations(a.recording) and not a.no_write:
        cache_profile(a.recording, analysis[0]["toa"], analysis[1])
    toas = timing_toas(a.recording, analysis, segments=a.segments)
    for t in toas:
        print("%-40s MJD %s  %8.1f us  S/N %5.1f  tau %+.5f  chi2r %.2f  pps %d"
              % (t["name"], t["mjd"], t["err_us"], t["snr"], t["tau"], t["chi2_red"], t["pps"]))
    keep = writable(toas)
    if len(keep) < len(toas):
        print("not written (S/N < %.0f, segments %.0f):" % (MIN_TOA_SNR, MIN_SEGMENT_SNR),
              ", ".join(t["name"] for t in toas if t not in keep))
    if not a.no_write and keep:
        print("written:", write_tim(keep), write_par())


if __name__ == "__main__":
    main()
