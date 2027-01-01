"""Robust offline SISO ARX identification and zero-order-hold inversion."""

import math
import warnings
from collections import deque
from dataclasses import dataclass
from typing import Optional

import numpy as np
from scipy.linalg import logm
from scipy.optimize import least_squares, minimize_scalar
from scipy.signal import cont2discrete, correlate, lfilter, ss2tf, tf2ss

from archive_ops import check_cancel, query_history
from app_support import CONFIG

PAPER = "Kovačević, Banjac & Milosavljević (2016), DOI 10.1186/s13634-016-0341-3"
HUBER_LIMIT = 1.5
MAX_INPUT_DELAY = 600
FIRST_ORDER_MIN = 1e-8
STABLE_LIMIT = 0.999999
GAIN_ZERO_TOL = 1e-8  # On normalized input coefficients.


@dataclass(frozen=True)
class Settings:
    order: int = 1
    delay: Optional[int] = None
    interval_ms: int = 0
    simulation_check: bool = True
    gain_sign: int = 0


@dataclass(frozen=True)
class ContinuousModel:
    numerator: tuple[float, ...]
    denominator: tuple[float, ...]
    delay_s: float
    roundtrip_error: float


@dataclass(frozen=True)
class Metrics:
    count: int
    rmse: float
    mae: float
    fit: float


@dataclass(frozen=True)
class DelaySearch:
    delay: int
    upper_bound: int
    seeds: tuple[int, ...]
    searched: int
    compare_count: int
    near_ties: int
    simulation_candidates: int = 0


@dataclass(frozen=True)
class Identification:
    times: np.ndarray
    inputs: np.ndarray
    actual: np.ndarray
    estimate: np.ndarray
    interval_ms: int
    a: np.ndarray
    b: np.ndarray
    c: float
    delay: int
    delay_search: Optional[DelaySearch]
    train_count: int
    downweighted: int
    sigma: float
    forgetting: tuple[Optional[float], Optional[float]]
    pole_radius: float
    metrics: Optional[Metrics]
    one_step: Optional[Metrics]
    baseline_metrics: Optional[Metrics]
    calibration: str
    continuous: Optional[ContinuousModel]
    zoh_issue: str
    diverged: bool
    gain_sign: int = 0
    measurement_stride: int = 1


def sample_trace(trace, times, exact):
    if not trace.times:
        return np.full(len(times), np.nan)
    stamps = np.asarray(trace.times, dtype=np.int64)
    observed = np.asarray(trace.values, dtype=float)
    indices = np.searchsorted(stamps, times, side="right") - 1
    present = indices >= 0
    indices = indices.clip(0)
    if exact and trace.period_ms:
        present &= stamps[indices] == times
    elif trace.period_ms:
        present &= times - stamps[indices] < trace.period_ms
    else:
        present &= times <= stamps[-1]
    return np.where(present, observed[indices], np.nan)


def identify_archive(archive, input_name, output_name, start, end, settings, cancel, report):
    by_name = {point.name: point for point in archive.points}
    input_point, output_point = by_name[input_name], by_name[output_name]
    source_step = math.lcm(input_point.period_ms, output_point.period_ms)
    step = settings.interval_ms or source_step or 1000
    if step <= 0 or start >= end:
        raise ValueError("辨识需要有效的起止时间和采样周期。")
    stride = 1
    native = output_point.period_ms
    if native and step % native:
        if native % step:
            raise ValueError(f"模型步长须能整除输出原始周期 {native / 1000:g} 秒，或为其整数倍。")
        if settings.order != 1:
            raise ValueError(f"细于输出原始周期的步长适用于一阶模型。高阶请选择 {native / 1000:g} 秒或其整数倍。")
        stride = native // step
    if (end - start) // step + 1 > 300_000:
        raise ValueError("采样点超过 30 万，请缩短时段或增大采样周期。")
    delay_limit = MAX_INPUT_DELAY if settings.delay is None else settings.delay
    if settings.delay is None and CONFIG.get("auto_delay_max_seconds") is not None:
        max_seconds = CONFIG["auto_delay_max_seconds"]
        if not isinstance(max_seconds, (int, float)) or max_seconds < 0:
            raise ValueError("配置 auto_delay_max_seconds 须为非负秒数或 null。")
        delay_limit = min(delay_limit, int(max_seconds * 1000 // step))
    needed_history = delay_limit + max(settings.order, stride)
    archive_start = archive.segments[0].start * 1000
    lead = max(start - needed_history * step - input_point.period_ms, archive_start)
    traces = query_history(archive, (input_name, output_name), lead, end, cancel,
                           lambda fraction, text: report(fraction * 0.5, text))
    by_trace = {trace.name: trace for trace in traces}
    actual = by_trace[output_name]
    stamp = np.searchsorted(actual.times, start)
    if actual.period_ms and stamp == len(actual.times):
        raise ValueError("指定区间内没有输出的原始采样。")
    anchor = actual.times[stamp] if actual.period_ms else start
    preserved = min(needed_history, max(0, (anchor - archive_start) // step))
    times = np.arange(anchor - preserved * step, end + 1, step, dtype=np.int64)
    inputs = sample_trace(by_trace[input_name], times, exact=False)
    values = sample_trace(actual, times, exact=True)
    if stride > 1:
        return identify_mixed_first_order(times, inputs, values, step, stride, settings, cancel,
                                          report, preserved, delay_limit)
    return identify(times, inputs, values, step, settings, cancel, report, first=preserved, max_delay=delay_limit)


def robust_scale(values):
    center = float(np.median(values))
    spread = float(np.median(np.abs(values - center))) * 1.4826
    if spread <= np.finfo(float).eps * max(abs(center), 1.0):
        spread = float(np.std(values))
    return center, spread or 1.0


def valid_regression_rows(valid, history, first=0):
    indices = np.arange(max(history, first), len(valid))
    missing = np.r_[0, np.cumsum(~valid)]
    return indices[(missing[indices + 1] - missing[indices - history]) == 0]


def regression_matrix(inputs, output, order, delay, first):
    indices = valid_regression_rows(np.isfinite(inputs) & np.isfinite(output), delay + order, first)
    past = indices[:, None] - np.arange(1, order + 1)
    forcing = indices[:, None] - delay - np.arange(1, order + 1)
    columns = np.column_stack((output[past], inputs[forcing], np.ones(len(indices))))
    return columns, output[indices]


def delay_comparison_rows(valid, order, minimum, first, max_delay=MAX_INPUT_DELAY):
    # A common set of rows with sufficient continuous history for every lag.
    edges = np.flatnonzero(np.diff(np.r_[False, valid, False].astype(int)))
    for upper in range(max_delay, -1, -1):
        history = upper + order
        if np.maximum(edges[1::2] - np.maximum(edges[::2] + history, first), 0).sum() >= minimum:
            return upper, valid_regression_rows(valid, history, first)
    raise ValueError("连续有效样本太少，无法估计输入滞后。")


def weighted_ar_projection(output, indices, order):
    past = indices[:, None] - np.arange(1, order + 1)
    regressors = np.column_stack((output[past], np.ones(len(indices))))
    target = output[indices]
    leverage = np.minimum(1.0, 4.0 / np.maximum(4.0, np.max(np.abs(output[past]), axis=1))) ** 2
    root = np.sqrt(leverage)
    for _ in range(3):
        basis = regressors * root[:, None]
        theta, _, rank, _ = np.linalg.lstsq(basis, target * root, rcond=None)
        if rank < basis.shape[1]:
            raise ValueError("输出变化不足，无法区分自动滞后候选。")
        errors = target - regressors @ theta
        scale = max(robust_scale(errors)[1], 1e-8)
        weight = np.minimum(1.0, HUBER_LIMIT * scale / np.maximum(np.abs(errors), 1e-15))
        root = np.sqrt(leverage * weight)
    projection = np.linalg.qr(regressors * root[:, None], mode="reduced")[0]
    weighted_output = target * root
    return root, projection, weighted_output - projection @ (projection.T @ weighted_output)


def correlation_seeds(inputs, indices, root, projection, residual, upper, radius, cancel, gain_sign=0):
    # Remove the common output autoregression from the input/output
    # correlations. FFT gives the whole lag profile without fitting a model
    # for every possible lag. Clip large amplitudes for this scouting pass.
    signal = np.clip(np.nan_to_num(inputs, nan=0.0, posinf=0.0, neginf=0.0), -8.0, 8.0)
    timeline = np.zeros(len(signal))
    # Search the pure delay d; the strictly proper ZOH dynamics use x[k-d-1].
    center = len(signal)

    def lag_dot(row, series):
        check_cancel(cancel)
        timeline[indices] = row
        return correlate(timeline, series, method="fft")[center:center + upper + 1]

    dot = lag_dot(root * residual, signal)
    energy = lag_dot(root ** 2, signal ** 2).copy()
    for column in projection.T:
        energy -= lag_dot(root * column, signal) ** 2
    score = np.zeros(upper + 1)
    useful = energy > 1e-12 * float(root @ root)
    result_energy = float(residual @ residual)
    if not np.any(useful) or result_energy <= 1e-18:
        raise ValueError("输入或输出缺少足够变化，无法自动估计滞后。")
    if gain_sign:
        useful &= gain_sign * dot > 0
        if not np.any(useful):
            raise ValueError("当前数据的滞后候选无法识别所选增益方向。")
    aligned = gain_sign * dot if gain_sign else np.abs(dot)
    score[useful] = aligned[useful] / np.sqrt(energy[useful] * result_energy)
    local_peaks = np.flatnonzero((score >= np.r_[-1.0, score[:-1]])
                                 & (score >= np.r_[score[1:], -1.0]) & useful)
    ranking = sorted(local_peaks, key=lambda delay: (-score[delay], delay))
    seeds = []
    for delay in ranking:
        if all(abs(delay - previous) > radius for previous in seeds):
            seeds.append(int(delay))
            if len(seeds) == 3:
                break
    if not seeds:
        raise ValueError("未能从数据中定位输入滞后的搜索起点。")
    return tuple(seeds)


def rank_tied_first_order_delays(inputs, output, indices, root, delays, cancel, gain_sign=0):
    """Compare nearby lag candidates on the same free-simulation output samples."""
    jumps = np.flatnonzero(np.diff(indices) != 1) + 1
    runs = np.split(indices, jumps)
    scores = {delay: math.inf for delay in delays}
    taus = np.geomspace(0.1, max(10, 5 * max(map(len, runs))), 16)
    for tau in taus:
        check_cancel(cancel)
        pole = float(np.clip(math.exp(-1 / tau), FIRST_ORDER_MIN, STABLE_LIMIT))
        denominator = [1.0, -pole]
        bias = np.concatenate([lfilter([1.0], denominator, np.ones(len(run))) for run in runs]) * root
        bias /= np.linalg.norm(bias)
        initial = np.concatenate([output[run[0] - 1] * pole ** np.arange(1, len(run) + 1)
                                  for run in runs])
        observed = (output[indices] - initial) * root
        observed -= bias * (bias @ observed)
        energy = float(observed @ observed)
        for delay in delays:
            driven = np.concatenate([lfilter([1.0], denominator, inputs[run - delay - 1])
                                     for run in runs]) * root
            driven -= bias * (bias @ driven)
            power = float(driven @ driven)
            cross = float(driven @ observed)
            if power > 1e-14 and (not gain_sign or gain_sign * cross > GAIN_ZERO_TOL * power):
                score = max(0.0, energy - cross ** 2 / power)
                scores[delay] = min(scores[delay], score)
    return {delay: score for delay, score in scores.items() if math.isfinite(score)}


def estimate_input_delay(inputs, output, order, minimum, first, cancel, report,
                         max_delay=MAX_INPUT_DELAY, gain_sign=0):
    valid = np.isfinite(inputs) & np.isfinite(output)
    upper, indices = delay_comparison_rows(valid, order, minimum, first, max_delay)
    report(0.5, "正在用条件互相关定位滞后初值")
    root, projection, residual = weighted_ar_projection(output, indices, order)
    radius = max(6, 2 * order)
    seeds = correlation_seeds(inputs, indices, root, projection, residual, upper, radius, cancel,
                              gain_sign if order == 1 else 0)
    candidates = sorted({delay for seed in seeds
                         for delay in range(max(0, seed - radius), min(upper, seed + radius) + 1)})
    weights_sum = float(root @ root)
    scores = {}
    offsets = indices[:, None] - np.arange(1, order + 1)

    def compare(delay):
        check_cancel(cancel)
        regressors = inputs[offsets - delay] * root[:, None]
        regressors -= projection @ (projection.T @ regressors)
        theta, _, rank, _ = np.linalg.lstsq(regressors, residual, rcond=1e-10)
        if rank == order and gain_matches(theta, gain_sign):
            error = residual - regressors @ theta
            scores[delay] = float(error @ error) / weights_sum

    for number, delay in enumerate(candidates, 1):
        if number == 1 or number % 5 == 0:
            report(0.54 + 0.09 * number / len(candidates),
                   f"正在比较附近滞后 · {number}/{len(candidates)}")
        compare(delay)
    if not scores:
        if gain_sign:
            raise ValueError("滞后候选中未找到符合所选增益方向的结果，请核对时段或手填已知滞后。")
        raise ValueError("滞后候选的输入列均缺少足够变化，请调整时段或降低阶次。")
    best = min(scores, key=scores.get)
    best_loss = scores[best]
    tie_limit = best_loss + max(0.01 * best_loss, 1e-12 * float(residual @ residual) / weights_sum)
    tied = tuple(delay for delay, score in scores.items() if score <= tie_limit)
    checked = set(candidates)
    simulation_candidates = 0
    if order == 1 and len(tied) > 1:
        report(0.64, f"用同区间一阶自由仿真区分 {len(tied)} 个接近的候选")
        simulated = rank_tied_first_order_delays(inputs, output, indices, root, tied, cancel, gain_sign)
        if simulated:
            best = min(simulated, key=simulated.get)
            # Scan a little farther only when the winner borders an unchecked sample.
            for _ in range(2 * radius):
                neighbors = [delay for delay in (best - 1, best + 1)
                             if 0 <= delay <= upper and delay not in checked]
                if not neighbors:
                    break
                checked.update(neighbors)
                for delay in neighbors:
                    compare(delay)
                additional = [delay for delay in neighbors if scores.get(delay, math.inf) <= tie_limit]
                if additional:
                    simulated.update(rank_tied_first_order_delays(
                        inputs, output, indices, root, additional, cancel, gain_sign))
                winner = min(simulated, key=simulated.get)
                if winner == best:
                    break
                best = winner
            simulation_candidates = len(simulated)
    near_ties = sum(value <= tie_limit for value in scores.values()) - 1
    return DelaySearch(best, upper, seeds, len(checked), len(indices), near_ties,
                       simulation_candidates)


def seed_fit(x, y, leverage, cancel):
    n = x.shape[1]
    end = min(len(y), max(32, 8 * n))
    while True:
        check_cancel(cancel)
        weighted = x[:end] * np.sqrt(leverage[:end, None])
        target = y[:end]
        theta, _, rank, singular = np.linalg.lstsq(weighted, target * np.sqrt(leverage[:end]), rcond=None)
        if rank == n and singular[0] / singular[-1] < 1e9:
            break
        if end == len(y):
            raise ValueError("辨识数据缺少足够的输入和输出变化，或阶次过高导致回归列相关。")
        end = min(len(y), 2 * end)
    for _ in range(6):
        errors = target - x[:end] @ theta
        sigma = max(robust_scale(errors)[1], 1e-8) if np.any(errors) else 1e-8
        weight = leverage[:end] * np.minimum(1.0, HUBER_LIMIT * sigma / np.maximum(np.abs(errors), 1e-15))
        root = np.sqrt(weight)
        weighted = x[:end] * root[:, None]
        theta = np.linalg.lstsq(weighted, target * root, rcond=None)[0]
    sigma = max(robust_scale(target - x[:end] @ theta)[1], 1e-8)
    if not np.any(target - x[:end] @ theta):
        sigma = 1e-8
    information = weighted.T @ weighted + np.eye(n) * 1e-10
    return theta, np.linalg.inv(information), sigma, end


def robust_recursive_fit(x, y, cancel, report):
    # Paper (10)–(13), (25), (31)–(34), with ARX instead of FIR regressors.
    # Limit leverage from outliers in lagged output and cap the scale innovation.
    leverage = np.minimum(1.0, 4.0 / np.maximum(4.0, np.max(np.abs(x[:, :-1]), axis=1))) ** 2
    theta, covariance, sigma, used = seed_fit(x, y, leverage, cancel)
    residuals = deque(maxlen=24)
    squared_sum = inside_count = 0.0
    variance = sigma * sigma
    lower = upper = None
    downweighted = int(np.count_nonzero(
        (np.abs(y[:used] - x[:used] @ theta) > HUBER_LIMIT * sigma) | (leverage[:used] < 0.999)))
    for index in range(used, len(y)):
        if index % 256 == 0:
            check_cancel(cancel)
            report(0.65 + 0.15 * index / len(y), f"正在辨识 · {index:,}/{len(y):,} 个样本")
        row = x[index]
        error = float(y[index] - row @ theta)
        # Huber-weighted variance with finite memory tracks changes in sensor noise.
        limited_error = min(abs(error), 8 * sigma)
        power = limited_error * min(limited_error, HUBER_LIMIT * sigma)
        variance = max(variance + (power - variance) / 160, 1e-16)
        sigma = math.sqrt(variance)
        normalized = abs(error) / sigma
        squared = min(normalized, HUBER_LIMIT) ** 2
        inside = float(normalized <= HUBER_LIMIT)
        if len(residuals) == residuals.maxlen:
            old_squared, old_inside = residuals[0]
            squared_sum -= old_squared
            inside_count -= old_inside
        residuals.append((squared, inside))
        squared_sum += squared
        inside_count += inside
        ratio = squared_sum / max(inside_count, 1.0)
        forgetting = max(0.985, min(0.999, 1.0 - ratio / 1000.0))
        lower = forgetting if lower is None else min(lower, forgetting)
        upper = forgetting if upper is None else max(upper, forgetting)
        weight = min(1.0, HUBER_LIMIT / max(normalized, 1e-15)) * leverage[index]
        downweighted += weight < 0.999
        direction = covariance @ row
        inverse_gain = forgetting / weight + float(row @ direction)
        if not math.isfinite(inverse_gain) or inverse_gain <= 0:
            raise ValueError("递推协方差失去数值稳定性，请降低阶次或更换辨识区间。")
        theta += direction * (error / inverse_gain)
        covariance = (covariance - np.outer(direction, direction) / inverse_gain) / forgetting
        if index % 256 == 0:
            covariance = (covariance + covariance.T) * 0.5
    if not np.isfinite(theta).all():
        raise ValueError("辨识参数非有限，请检查数据和模型阶次。")
    return theta, sigma, (lower, upper), int(downweighted)


def constrain_first_order(x, target, theta):
    if FIRST_ORDER_MIN <= theta[0] <= STABLE_LIMIT:
        return theta
    # Refit the remaining coefficients when the unconstrained RLS seed
    # cannot represent a stable, real, first-order continuous plant.
    constrained = theta.copy()
    for _ in range(6):
        residual = target - x @ constrained
        scale = max(robust_scale(residual)[1], 1e-8)
        root = np.sqrt(np.minimum(1.0, HUBER_LIMIT * scale / np.maximum(np.abs(residual), 1e-15)))
        fit = np.linalg.lstsq(x * root[:, None], target * root, rcond=None)[0]
        pole = np.clip(fit[0], FIRST_ORDER_MIN, STABLE_LIMIT)
        if pole != fit[0]:
            fit[0] = pole
            fit[1:] = np.linalg.lstsq(x[:, 1:] * root[:, None], (target - pole * x[:, 0]) * root,
                                      rcond=None)[0]
        constrained = fit
    return constrained



def gain_matches(taps, gain_sign):
    # For a stable real denominator, its value at z=1 is positive.
    return not gain_sign or gain_sign * float(np.sum(taps)) > GAIN_ZERO_TOL


def signed_input_fit(inputs, target, gain_sign, intercept=None):
    """Weighted least squares with a sign bound on the sum of input coefficients."""
    matrix = inputs if intercept is None else np.column_stack((inputs, intercept))
    fit = np.linalg.lstsq(matrix, target, rcond=1e-12)[0]
    if not gain_sign or gain_sign * fit[:inputs.shape[1]].sum() >= 0:
        return fit
    # If the unconstrained solution violates the bound, refit at sum(b)=0.
    differences = inputs[:, 1:] - inputs[:, :1]
    boundary = differences if intercept is None else np.column_stack((differences, intercept))
    free = np.linalg.lstsq(boundary, target, rcond=1e-12)[0]
    return np.r_[-free[:inputs.shape[1]-1].sum(), free]


def constrain_gain_direction(x, target, theta, order, gain_sign, cancel):
    """Refit the input terms and bias when the recursive estimate violates the constraint."""
    ar = theta[:order]
    radius = np.max(np.abs(np.roots(np.r_[1, -ar])))
    if radius >= 1:
        ar = reflection_to_ar(ar_to_reflection(ar))
    elif gain_matches(theta[order:-1], gain_sign):
        return theta
    remainder = target - x[:, :order] @ ar
    fit = theta[order:].copy()
    for _ in range(8):
        check_cancel(cancel)
        residual = remainder - x[:, order:] @ fit
        scale = max(robust_scale(residual)[1], 1e-8)
        root = np.sqrt(np.minimum(1.0, HUBER_LIMIT * scale / np.maximum(np.abs(residual), 1e-15)))
        fit = signed_input_fit(x[:, order:-1] * root[:, None], remainder * root, gain_sign,
                               x[:, -1] * root)
    return np.r_[ar, fit]


def simulation(inputs, output, theta, order, delay, cancel, first=0):
    estimated = np.full(len(output), np.nan)
    good = np.isfinite(inputs) & np.isfinite(output)
    boundaries = np.flatnonzero(np.diff(np.r_[False, good, False].astype(int)))
    lag = delay + order
    offsets = np.arange(1, order + 1)
    diverged = False
    for begin, end in zip(boundaries[::2], boundaries[1::2]):
        first_sample = max(first, begin + lag)
        if first_sample >= end:
            continue
        check_cancel(cancel)
        history = output[first_sample - order:first_sample][::-1].copy()
        for k in range(first_sample, end):
            if k % 512 == 0:
                check_cancel(cancel)
            controls = inputs[k - delay - offsets]
            value = float(theta[:order] @ history + theta[order:-1] @ controls + theta[-1])
            if not math.isfinite(value) or abs(value) > 1e100:
                diverged = True
                break
            estimated[k] = value
            history[1:] = history[:-1]
            history[0] = value
    return estimated, diverged


def model_metrics(actual, estimate, diverged=False):
    if diverged:
        return None
    mask = np.isfinite(actual) & np.isfinite(estimate)
    y = actual[mask]
    errors = estimate[mask] - y
    if len(y) < 3:
        return None
    magnitude = np.linalg.norm(y - np.mean(y))
    fit = 100.0 * (1.0 - np.linalg.norm(errors) / magnitude) if magnitude > 0 else math.nan
    return Metrics(len(y), float(np.sqrt(np.mean(errors ** 2))), float(np.mean(np.abs(errors))), float(fit))


def reflection_to_ar(reflection):
    """Step-up recursion for a Schur-stable autoregression."""
    result = np.empty(0)
    for coefficient in reflection:
        result = np.r_[result - coefficient * result[::-1], coefficient]
    return result


def ar_to_reflection(ar):
    poles = np.roots(np.r_[1, -ar])
    if np.any(np.abs(poles) >= 1):
        poles = poles / np.maximum(1, np.abs(poles) / 0.9999)
        ar = -np.poly(poles)[1:].real
    result = np.empty(len(ar))
    for index in range(len(ar) - 1, -1, -1):
        coefficient = float(np.clip(ar[-1], -0.99999, 0.99999))
        result[index] = coefficient
        head = ar[:-1]
        ar = (head + coefficient * head[::-1]) / (1 - coefficient ** 2)
    return result


def simulation_blocks(inputs, output, order, delay, horizon, first):
    valid = np.isfinite(inputs) & np.isfinite(output)
    edges = np.flatnonzero(np.diff(np.r_[False, valid, False].astype(int)))
    lag = delay + order
    windows = [(begin, min(begin + horizon, stop))
               for start, stop in zip(edges[::2], edges[1::2])
               for begin in range(max(first, start + lag), stop, horizon)]
    width = max((stop - begin for begin, stop in windows), default=0)
    length = np.array([stop - begin for begin, stop in windows], dtype=int)
    expected = np.zeros((len(windows), width))
    forcing = np.zeros((len(windows), width, order))
    past = np.zeros((len(windows), order))
    for row, (begin, stop) in enumerate(windows):
        past[row, :] = output[begin - order:begin][::-1]
        expected[row, :stop-begin] = output[begin:stop]
        for offset in range(1, order + 1):
            forcing[row, :stop-begin, offset-1] = inputs[begin-delay-offset:stop-delay-offset]
    return forcing, past, expected, np.arange(width)[None, :] < length[:, None]


def refine_simulation(inputs, output, theta, order, delay, horizon, cancel, first=0, gain_sign=0):
    forcing, initial, expected, valid = simulation_blocks(inputs, output, order, delay, horizon, first)
    if np.count_nonzero(valid) < 6 * len(theta):
        return None
    start = np.r_[ar_to_reflection(theta[:order]), theta[order:]]
    lower = np.full(order, -STABLE_LIMIT)
    if order == 1:
        lower[0] = FIRST_ORDER_MIN
    start[:order] = np.clip(start[:order], lower, STABLE_LIMIT)
    lower = np.r_[lower, np.full(order + 1, -np.inf)]
    upper = np.r_[np.full(order, STABLE_LIMIT), np.full(order + 1, np.inf)]
    if gain_sign:
        start[order] = gain_sign * max(0.0, gain_sign * start[order:-1].sum())
        if gain_sign > 0:
            lower[order] = 0
        else:
            upper[order] = 0

    def residual(parameters):
        check_cancel(cancel)
        ar = reflection_to_ar(parameters[:order])
        taps = parameters[order:-1]
        if gain_sign:
            taps = taps.copy()
            taps[0] -= taps[1:].sum()
        forcing_values = forcing @ taps + parameters[-1]
        state = np.column_stack([initial[:, :order-index] @ ar[index:] for index in range(order)])
        simulated = lfilter([1], np.r_[1, -ar], forcing_values, axis=1, zi=state)[0]
        return (simulated - expected)[valid]

    try:
        scale = max(0.02, robust_scale(residual(start))[1])
        def huber_cost(errors):
            normalized = np.abs(errors) / scale
            return float(np.sum(np.where(normalized <= 1, normalized ** 2, 2 * normalized - 1)))

        fit = least_squares(residual, start, loss="huber", f_scale=scale, x_scale="jac",
                            bounds=(lower, upper), max_nfev=65)
        candidate = np.r_[reflection_to_ar(fit.x[:order]), fit.x[order:]]
        if gain_sign:
            candidate[order] -= candidate[order+1:-1].sum()
        if not np.isfinite(candidate).all() or np.max(np.abs(np.roots(np.r_[1, -candidate[:order]]))) >= 1:
            return None
        if huber_cost(fit.fun) > huber_cost(residual(start)):
            return None
        return candidate
    except (ValueError, np.linalg.LinAlgError):
        return None



def refine_first_order(inputs, output, theta, delay, cancel, first, gain_sign=0):
    """Profile linear input gain and intercept over the stable real pole.

    For a fixed pole, free simulation is linear in b and c. Use common-window
    initial conditions and Huber IRLS for those two coefficients, then search
    the remaining scalar time constant. This avoids a boundary RLS seed
    trapping a joint (a, b, c) optimization.
    """
    valid = np.isfinite(inputs) & np.isfinite(output)
    edges = np.flatnonzero(np.diff(np.r_[False, valid, False].astype(int)))
    runs = [np.arange(max(first, begin + delay + 1), end)
            for begin, end in zip(edges[::2], edges[1::2])
            if max(first, begin + delay + 1) < end]
    if not runs or sum(map(len, runs)) < 18:
        return None
    observed = np.concatenate([output[run] for run in runs])
    baseline, _ = simulation(inputs, output, theta, 1, delay, cancel, first)
    initial_errors = np.concatenate([baseline[run] - output[run] for run in runs])
    scale = max(0.02, robust_scale(initial_errors)[1])
    def profile(log_tau):
        check_cancel(cancel)
        pole = float(np.clip(math.exp(-1.0 / math.exp(log_tau)), FIRST_ORDER_MIN, STABLE_LIMIT))
        denominator = [1.0, -pole]
        driven = np.concatenate([lfilter([1.0], denominator, inputs[run - delay - 1]) for run in runs])
        offset = np.concatenate([lfilter([1.0], denominator, np.ones(len(run))) for run in runs])
        transient = np.concatenate([output[run[0] - 1] * pole ** np.arange(1, len(run) + 1)
                                    for run in runs])
        basis = np.column_stack((driven, offset))
        norms = np.maximum(np.linalg.norm(basis, axis=0), 1e-15)
        scaled = basis / norms
        target = observed - transient
        beta = signed_input_fit(scaled[:, :1], target, gain_sign, scaled[:, 1])
        for _ in range(6):
            errors = scaled @ beta - target
            root = np.sqrt(np.minimum(1.0, scale / np.maximum(np.abs(errors), 1e-15)))
            updated = signed_input_fit(scaled[:, :1] * root[:, None], target * root,
                                       gain_sign, scaled[:, 1] * root)
            if np.linalg.norm(updated - beta) <= 1e-8 * max(1.0, np.linalg.norm(beta)):
                beta = updated
                break
            beta = updated
        errors = (scaled @ beta - target) / scale
        absolute = np.abs(errors)
        loss = float(np.sum(np.where(absolute <= 1, errors ** 2, 2 * absolute - 1)))
        return loss, np.r_[pole, beta / norms]
    return search_first_order_pole(profile)


def search_first_order_pole(profile):
    low = math.log(-1.0 / math.log(FIRST_ORDER_MIN))
    high = math.log(-1.0 / math.log(STABLE_LIMIT))
    grid = np.linspace(low, high, 48)
    scores = [profile(value) for value in grid]
    candidates = list(scores)
    for index in sorted(range(len(grid)), key=lambda index: scores[index][0])[:3]:
        left, right = grid[max(0, index-1)], grid[min(len(grid)-1, index+1)]
        fit = minimize_scalar(lambda value: profile(value)[0], bounds=(left, right),
                              method="bounded", options={"xatol": 1e-5, "maxiter": 35})
        candidates.append(profile(fit.x))
    return min(candidates, key=lambda item: item[0])[1]


def mixed_rate_projection(driven, offset, target, gain_sign, scale=None):
    """Fit b and c at a fixed pole, using only actual output observations."""
    norms = np.maximum(np.sqrt([driven @ driven, offset @ offset]), 1e-15)
    input_basis, bias_basis = driven / norms[0], offset / norms[1]
    beta = signed_input_fit(input_basis[:, None], target, gain_sign, bias_basis)
    residual = target - beta[0] * input_basis - beta[1] * bias_basis
    for _ in range(6 if scale is not None else 0):
        weight = np.sqrt(np.minimum(1.0, scale / np.maximum(np.abs(residual), 1e-15)))
        updated = signed_input_fit((input_basis * weight)[:, None], target * weight,
                                   gain_sign, bias_basis * weight)
        residual = target - updated[0] * input_basis - updated[1] * bias_basis
        converged = np.linalg.norm(updated - beta) <= 1e-8 * max(1.0, np.linalg.norm(beta))
        beta = updated
        if converged:
            break
    absolute = np.abs(residual)
    loss = float(np.mean(residual ** 2 if scale is None else
                         np.where(absolute <= scale, residual ** 2, scale * (2 * absolute - scale))))
    return loss, beta / norms


def identify_mixed_first_order(times, inputs, actual, step, stride, settings, cancel, report, first, max_delay):
    """Evolve a first-order ZOH model at step and measure output every stride steps."""
    sign, delay = settings.gain_sign, settings.delay
    if sign not in (-1, 0, 1) or (delay is not None and not 0 <= delay <= MAX_INPUT_DELAY):
        raise ValueError("请选择有效的增益方向和输入滞后（自动或 0–600 个样本）。")
    observed = np.flatnonzero(np.isfinite(actual))
    selected = observed[observed >= first]
    if len(selected) < 24 or np.isfinite(inputs[first:]).sum() < 24:
        raise ValueError("原始实测数据不足，请延长辨识时段。")
    uc, us = robust_scale(inputs[first:][np.isfinite(inputs[first:])])
    yc, ys = robust_scale(actual[selected])
    u, y = (inputs - uc) / us, (actual - yc) / ys
    pairs = selected[selected >= stride]
    pairs = pairs[np.isfinite(y[pairs - stride])]
    missing = np.r_[0, np.cumsum(~np.isfinite(u))]
    offsets = np.arange(1, stride + 1)

    def usable(lag, common=False):
        if common:
            indices = pairs[pairs >= lag + stride]
            return indices[missing[indices] == missing[indices - lag - stride]]
        end = pairs[pairs >= lag + stride] - lag
        return end[missing[end] == missing[end - stride]] + lag

    def paired_profile(pole, at, drive, scale=None):
        weights = pole ** (offsets - 1)
        basis = np.einsum("ij,j->i", drive, weights)
        target = y[at] - pole ** stride * y[at - stride]
        return mixed_rate_projection(basis, np.full(len(at), weights.sum()), target, sign, scale)

    search = None
    if delay is None:
        report(0.53, "正在按共同实测样本搜索输入滞后")
        upper = max_delay
        compare_count = max(24, min(512, len(pairs) // 3))
        at = usable(upper, common=True)
        while len(at) < compare_count and upper:
            upper //= 2
            at = usable(upper, common=True)
        if len(at) < 24:
            raise ValueError("缺少足够的共同实测点，无法比较输入滞后。")
        count = len(at)
        at = at[::math.ceil(count / 2048)]
        spacing = max(1, math.ceil((upper + 1) / 80))
        poles = np.exp(-1 / np.geomspace(max(0.1, stride / 10), max(1.0, len(y)), 12))
        scores = {}

        def compare(lag):
            if lag not in scores:
                check_cancel(cancel)
                drive = u[at[:, None] - lag - offsets]
                scores[lag] = min(paired_profile(pole, at, drive)[0] for pole in poles)
            return scores[lag]

        coarse = {*range(0, upper + 1, spacing), upper}
        seeds = tuple(sorted(coarse, key=lambda lag: (compare(lag), lag))[:3])
        for seed in seeds:
            for lag in range(max(0, seed - spacing), min(upper, seed + spacing) + 1):
                compare(lag)
        delay = min(scores, key=lambda lag: (scores[lag], lag))
        near = sum(loss <= 1.01 * scores[delay] for loss in scores.values()) - 1
        search = DelaySearch(delay, upper, seeds, len(scores), len(at), near)

    at = usable(delay)
    if len(at) < 24:
        raise ValueError("原始输出的相邻实测点或滞后输入不足，请延长时段或减小滞后。")
    drive = u[at[:, None] - delay - offsets]
    report(0.65, "正在按原始输出的相邻实测点辨识一阶模型")

    def fit_pole(coefficients):
        def profile(log_tau):
            check_cancel(cancel)
            pole = float(np.clip(math.exp(-1.0 / math.exp(log_tau)), FIRST_ORDER_MIN, STABLE_LIMIT))
            loss, beta = coefficients(pole)
            return loss, np.r_[pole, beta]
        return search_first_order_pole(profile)

    pair_scale = max(0.02, HUBER_LIMIT * robust_scale(y[at] - y[at - stride])[1])
    theta = fit_pole(lambda pole: paired_profile(pole, at, drive, pair_scale))
    # Each input run needs one genuine output initial condition. Missing output
    # within the run does not interrupt propagation or create observations.
    edges = np.flatnonzero(np.diff(np.r_[False, np.isfinite(u), False]))
    runs = []
    for begin, end in zip(edges[::2], edges[1::2]):
        begin, end = begin + delay + 1, min(len(y), end + delay + 1)
        if end <= max(begin, first):
            continue
        seed_at = np.searchsorted(observed, max(first, begin) - 1, side="right") - 1
        if seed_at < 0 or observed[seed_at] < begin - 1:
            seed_at += 1
        if seed_at >= len(observed) or observed[seed_at] >= end - 1:
            continue
        seed = int(observed[seed_at])
        stamps = np.arange(seed + 1, end)
        scored = (stamps >= first) & np.isfinite(y[stamps])
        runs.append((seed, stamps, scored))

    def predict(parameters):
        pole, b, c = parameters
        estimate = np.full(len(y), np.nan)
        for seed, stamps, _ in runs:
            check_cancel(cancel)
            estimate[stamps] = y[seed] * pole ** (stamps - seed) + lfilter(
                [1.0], [1.0, -pole], b * u[stamps - delay - 1] + c)
        return estimate * ys + yc

    prediction = predict(theta)
    metrics = model_metrics(actual[first:], prediction[first:])
    initial_metrics = None
    calibration = "按相邻实测点之间的多步差分关系进行 Huber 鲁棒辨识。"
    if settings.simulation_check and metrics is not None:
        report(0.83, "正在对实测输出评分点进行整段仿真校正")
        scored_runs = [(seed, stamps, mask) for seed, stamps, mask in runs if mask.any()]
        target = np.concatenate([y[stamps[mask]] for _, stamps, mask in scored_runs])
        errors = np.concatenate([(prediction[stamps[mask]] - actual[stamps[mask]]) / ys
                                 for _, stamps, mask in scored_runs])
        sim_scale = max(0.02, HUBER_LIMIT * robust_scale(errors)[1])

        def simulation_profile(pole):
            driven, bias, initial = [], [], []
            for seed, stamps, mask in scored_runs:
                den = [1.0, -pole]
                driven.append(lfilter([1.0], den, u[stamps - delay - 1])[mask])
                bias.append(-np.expm1((stamps[mask] - seed) * math.log(pole)) / (1.0 - pole))
                initial.append(y[seed] * pole ** (stamps[mask] - seed))
            return mixed_rate_projection(np.concatenate(driven), np.concatenate(bias),
                                         target - np.concatenate(initial), sign, sim_scale)

        candidate = fit_pole(simulation_profile)
        proposed = predict(candidate)
        proposed_metrics = model_metrics(actual[first:], proposed[first:])
        if (gain_matches(candidate[1:2], sign) and proposed_metrics is not None
                and (not gain_matches(theta[1:2], sign) or proposed_metrics.rmse < metrics.rmse - ys * 1e-9)):
            initial_metrics = metrics if gain_matches(theta[1:2], sign) else None
            theta, prediction, metrics = candidate, proposed, proposed_metrics
            calibration = "采用整段仿真校正，按原始实测输出联合重估极点、输入系数和截距。"
        else:
            calibration += "保留满足约束的初始辨识结果。"
    if not gain_matches(theta[1:2], sign):
        direction = "正" if sign > 0 else "负"
        raise ValueError(f"当前时段在 {delay * step / 1000:g} 秒滞后下未辨识出有效的{direction}增益。"
                         "请核对测点、滞后或所选时段。")

    pole, coefficient, bias = theta
    weights = pole ** (offsets - 1)
    paired_sim = pole ** stride * y[at - stride] + coefficient * np.einsum("ij,j->i", drive, weights) + bias * weights.sum()
    residual = y[at] - paired_sim
    sigma = robust_scale(residual)[1]
    downweighted = int(np.sum(np.abs(residual) > pair_scale))
    a, b = np.array([pole]), np.array([coefficient * ys / us])
    c = float(bias * ys + yc * (1.0 - pole) - uc * b[0])
    report(0.94, "正在按模型步长换算 ZOH 传递函数")
    if pole >= STABLE_LIMIT - 1e-9:
        continuous, issue = None, "一阶极点达到稳定约束边界，当前时段无法可靠估计连续模型的稳态参数。"
    else:
        try:
            continuous, issue = inverse_zoh(a, b, delay, step / 1000.0), ""
        except (ValueError, np.linalg.LinAlgError) as error:
            continuous, issue = None, str(error)
    one_step = model_metrics(actual[at], paired_sim * ys + yc)
    check_cancel(cancel)
    return Identification(times[first:], inputs[first:], actual[first:], prediction[first:], step, a, b, c, delay,
                          search, len(at), downweighted, sigma * ys, (None, None), float(pole), metrics,
                          one_step, initial_metrics, calibration, continuous, issue, False, sign, stride)


def markov(ad, bd, c, d, count):
    result = [float(d[0, 0])]
    state = bd
    for _ in range(count):
        result.append(float((c @ state)[0, 0]))
        state = ad @ state
    return np.asarray(result)


def inverse_zoh(a, b, delay, period):
    # The HMI delay d is the separate factor z^(-d). Its continuous
    # counterpart is exp(-d*period*s); invert only the rational part.
    transport_delay = delay * period
    den = np.trim_zeros(np.r_[1.0, -np.asarray(a, dtype=float)], "b")
    b = np.trim_zeros(np.asarray(b, dtype=float), "b")
    if not len(b):
        return ContinuousModel((0.0,), (1.0,), transport_delay, 0.0)
    if len(b) >= len(den):
        raise ValueError("离散动态含无法消去的零极点，无法构造有限阶 ZOH 等效模型。")
    num = np.pad(b, (1, len(den) - len(b) - 1))
    if np.min(np.abs(np.roots(den))) <= 1e-12:
        raise ValueError("离散动态含零或数值上接近零的极点，无法得到可信的有限阶 ZOH 等效模型。")
    # tf2ss trims leading zeros itself; these zeros express strict properness.
    ad, bd, c, d = tf2ss(np.trim_zeros(num, "f"), den)
    n = len(ad)
    transition = np.eye(n + 1)
    transition[:n, :n], transition[:n, n:] = ad, bd
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        generator = logm(transition) / period
    if not np.isfinite(generator).all():
        raise ValueError("ZOH 矩阵对数未得到有限解。")
    ac, bc = generator[:n, :n], generator[:n, n:]
    imaginary = max(np.max(np.abs(ac.imag)), np.max(np.abs(bc.imag)))
    scale = max(1.0, float(np.max(np.abs(ac))), float(np.max(np.abs(bc))))
    if imaginary > 1e-10 * scale:
        raise ValueError("当前 ZOH 矩阵对数分支未得到同阶实系数连续传函，请核查离散极点。")
    ac, bc = ac.real, bc.real
    a2, b2, c2, d2, _ = cont2discrete((ac, bc, c, d), period, method="zoh")
    samples = 2 * (n + len(ac)) + 2
    before, after = markov(ad, bd, c, d, samples), markov(a2, b2, c2, d2, samples)
    error = float(np.max(np.abs(before - after)) / max(np.max(np.abs(before)), 1e-14))
    if not math.isfinite(error) or error > 1e-6:
        raise ValueError("ZOH 逆转换后的重离散化未通过误差核验。")
    nc, dc = ss2tf(ac, bc, c, d)
    nc = nc[0]
    significant = np.flatnonzero(np.abs(nc) > np.max(np.abs(nc)) * 1e-13)
    nc = nc[significant[0]:] if len(significant) else nc[-1:]
    return ContinuousModel(tuple(nc.tolist()), tuple(dc.tolist()), transport_delay, error)


def identify(times, inputs, actual, step, settings, cancel, report, first=0, max_delay=MAX_INPUT_DELAY):
    order, delay = settings.order, settings.delay
    gain_sign = settings.gain_sign
    if gain_sign not in (-1, 0, 1):
        raise ValueError("请选择正增益、负增益或不限制。")
    if not 1 <= order <= 8 or (delay is not None and not 0 <= delay <= MAX_INPUT_DELAY):
        raise ValueError("阶次为 1–8，滞后可填自动或 0–600 个样本。")
    valid = np.isfinite(inputs) & np.isfinite(actual)
    minimum = max(24, 6 * (2 * order + 1))
    in_window = valid[first:]
    count = int(in_window.sum())
    if count < minimum:
        raise ValueError("有效数据太少，请延长区间或降低阶次。")
    u_center, u_scale = robust_scale(inputs[first:][in_window])
    y_center, y_scale = robust_scale(actual[first:][in_window])
    u, y = (inputs - u_center) / u_scale, (actual - y_center) / y_scale
    search = None
    if delay is None:
        comparison_minimum = max(minimum, min(512, count // 3))
        search = estimate_input_delay(u, y, order, comparison_minimum, first, cancel, report,
                                      max_delay, gain_sign)
        delay = search.delay
    x, target = regression_matrix(u, y, order, delay, first)
    if len(target) < minimum:
        raise ValueError("有效连续样本不足，请延长区间或减小输入滞后。")

    report(0.65, "正在使用完整时段进行鲁棒最小二乘辨识")
    theta, sigma, forgetting, downweighted = robust_recursive_fit(x, target, cancel, report)
    raw_only = not settings.simulation_check and not gain_sign
    calibration = ("原始鲁棒递推最小二乘，保留辨识系数。"
                   if raw_only else "鲁棒递推最小二乘。")
    if not raw_only and order == 1 and not FIRST_ORDER_MIN <= theta[0] <= STABLE_LIMIT:
        theta = constrain_first_order(x, target, theta)
        calibration = "递推初值经一阶实稳定极点约束后重新拟合。"
    if gain_sign:
        theta = constrain_gain_direction(x, target, theta, order, gain_sign, cancel)
    baseline_has_gain = gain_matches(theta[order:-1], gain_sign)
    prediction, diverged = simulation(u, y, theta, order, delay, cancel, first)
    estimate = prediction * y_scale + y_center
    metrics = model_metrics(actual, estimate, diverged)
    baseline_metrics = None
    if settings.simulation_check:
        horizon = max(24, min(1200, max(math.ceil(60_000 / step), 3 * delay)))
        report(0.83, "正在联合校正动态参数和截距")
        if order == 1:
            candidate = refine_first_order(u, y, theta, delay, cancel, first, gain_sign)
        else:
            candidate = refine_simulation(u, y, theta, order, delay, horizon, cancel, first, gain_sign)
        calibration += "仿真校正未降低整段自由仿真 RMSE。"
        if order == 1 and candidate is not None and not gain_matches(candidate[1:-1], gain_sign):
            trial, failed = simulation(u, y, candidate, order, delay, cancel, first)
            reference = model_metrics(actual, trial * y_scale + y_center, failed)
            direction = "正" if gain_sign > 0 else "负"
            delay_s = delay * step / 1000
            error = f"\n近零增益参考曲线的 RMSE 为 {reference.rmse:.3g}。" if reference is not None else ""
            raise ValueError(
                f"当前时段和 {delay_s:g} 秒滞后下，整段校正的最优解增益接近零，"
                f"未能辨识出有效的{direction}增益。{error}"
                "\n请核对滞后设置，或选择有独立输入变化的时段。"
            )
        if candidate is not None and gain_matches(candidate[order:-1], gain_sign):
            trial, failed = simulation(u, y, candidate, order, delay, cancel, first)
            trial_estimate = trial * y_scale + y_center
            trial_metrics = model_metrics(actual, trial_estimate, failed)
            improves = trial_metrics is not None and (
                not baseline_has_gain or metrics is None or (trial_metrics.count == metrics.count
                                    and trial_metrics.rmse + y_scale * 1e-9 < metrics.rmse)
            )
            if improves:
                calibration = ("采用整段一阶仿真校正，联合重估极点、输入系数和截距。"
                               if order == 1 else
                               f"采用稳定分段仿真校正 · 每段最多 {horizon} 个样本 · 在选定时段比较误差。")
                baseline_metrics = metrics if baseline_has_gain else None
                theta, estimate, metrics, diverged = candidate, trial_estimate, trial_metrics, failed

    if not gain_matches(theta[order:-1], gain_sign):
        direction = "正" if gain_sign > 0 else "负"
        raise ValueError(f"当前时段未辨识出有效的{direction}增益，最优方向约束解接近零。"
                         "请核对测点、滞后或所选时段。")
    a = theta[:order].copy()
    b = theta[order:-1] * y_scale / u_scale
    c = float(theta[-1] * y_scale + y_center * (1.0 - a.sum()) - u_center * b.sum())
    report(0.94, "正在计算同区间误差并换算 ZOH 传递函数")
    one_step = model_metrics(target * y_scale + y_center, (x @ theta) * y_scale + y_center)
    radius = float(np.max(np.abs(np.roots(np.r_[1.0, -a]))))
    if gain_sign and (radius >= 1 or 1 - a.sum() <= 0):
        raise ValueError("当前模型无法可靠计算有符号的稳态增益，请降低阶次或调整时段。")
    if raw_only and radius >= 1:
        continuous, issue = None, "原始递推模型存在单位圆上或单位圆外极点，稳定连续传函不可用。"
    elif settings.simulation_check and order == 1 and a[0] >= STABLE_LIMIT - 1e-9:
        continuous, issue = None, "一阶极点达到稳定约束边界，当前时段无法可靠估计连续模型的稳态参数。"
    else:
        try:
            continuous, issue = inverse_zoh(a, b, delay, step / 1000.0), ""
        except (ValueError, np.linalg.LinAlgError) as error:
            continuous, issue = None, str(error)
    check_cancel(cancel)
    return Identification(times[first:], inputs[first:], actual[first:], estimate[first:], step, a, b, c, delay, search, len(target),
                          downweighted, sigma * y_scale, forgetting, radius, metrics, one_step,
                          baseline_metrics, calibration, continuous, issue, diverged, gain_sign)


def polynomial(coefficients, terms):
    parts = []
    for value, term in zip(coefficients, terms):
        if value == 0:
            continue
        number = f"{abs(value):.15g}" + (f"·{term}" if term else "")
        parts.append((value, number))
    if not parts:
        return "0"
    first, *rest = parts
    return ("−" if first[0] < 0 else "") + first[1] + "".join(
        (" − " if value < 0 else " + ") + text for value, text in rest)


def model_text(result):
    a, b = result.a, result.b
    terms = [f"y[k−{i}]" for i in range(1, len(a) + 1)]
    terms += [f"x[k−{i}]" for i in range(result.delay + 1, result.delay + len(b) + 1)]
    equation = "y[k] = " + polynomial([*a, *b, result.c], [*terms, ""])
    numerator = polynomial(b, [f"z^−{i}" for i in range(1, len(b) + 1)])
    denominator = polynomial([1, *(-a)], ["", *[f"z^−{i}" for i in range(1, len(a) + 1)]])
    discrete_delay = f"z^−{result.delay} · " if result.delay else ""
    discrete = f"G(z) = {discrete_delay}({numerator}) / ({denominator})"
    model = result.continuous
    if model is None:
        continuous = result.zoh_issue
    else:
        def powers(length):
            return ["" if i == 0 else "s" if i == 1 else f"s^{i}" for i in range(length - 1, -1, -1)]

        exponent = "s" if model.delay_s == 1.0 else f"{model.delay_s:.15g}·s"
        delay = f"e^(−{exponent}) · " if model.delay_s else ""
        num = polynomial(model.numerator, powers(len(model.numerator)))
        den = polynomial(model.denominator, powers(len(model.denominator)))
        continuous = f"G(s) = {delay}({num}) / ({den})"
    return equation, discrete, continuous


def residual_diagnostics(result):
    """Descriptive same-window one-step residual correlations on uninterrupted runs."""
    if result.measurement_stride > 1:
        return "混合周期模式的预测残差按相邻原始实测点计算。"
    n, d = len(result.a), result.delay
    valid = np.isfinite(result.inputs) & np.isfinite(result.actual)
    indices = valid_regression_rows(valid, d + n)
    if len(indices) < 30:
        return "所选窗口内可计算一步残差的连续历史不足。"
    prediction = np.full(len(valid), np.nan)
    prediction[indices] = result.c
    for offset in range(1, n + 1):
        prediction[indices] += result.a[offset - 1] * result.actual[indices - offset]
        prediction[indices] += result.b[offset - 1] * result.inputs[indices - d - offset]
    residual = result.actual - prediction
    values = residual[indices]
    values = values - values.mean()
    energy = float(values @ values)
    if energy <= 1e-24:
        return "一步残差接近零，相关诊断无足够数值变化。"
    correlations = []
    mean = float(residual[indices].mean())
    for lag in range(1, min(20, len(indices) // 5) + 1):
        paired = indices[indices >= lag]
        paired = paired[np.isfinite(residual[paired - lag])]
        if len(paired) >= 20:
            corr = float((residual[paired] - mean) @ (residual[paired - lag] - mean) / energy)
            correlations.append((lag, corr))
    lag, peak = max(correlations, key=lambda pair: abs(pair[1]))
    bound = 1.96 / math.sqrt(len(indices))
    return (f"训练窗口一步残差 {len(indices):,} 点，前 20 阶最大自相关 {peak:.3g}（第 {lag} 阶）。"
            f"白噪声近似参考界 ±{bound:.3g}。同数据拟合和参数估计会影响参考界，供诊断使用。")


def offset_diagnostics(result):
    gap = float(1.0 - result.a.sum())
    notes = [f"差分截距 c={result.c:.6g}（每采样步）。"]
    if result.pole_radius >= 1:
        notes.append(f"警告：最大离散极点模为 {result.pole_radius:.8g}，已达到或超过 1，"
                     "模型缺少渐近稳定性。请核对自由仿真误差。")
    elif abs(gap) > 1e-12 and not (len(result.a) == 1 and result.a[0] >= STABLE_LIMIT - 1e-9):
        gain, equilibrium_offset = float(result.b.sum() / gap), result.c / gap
        reference = float(np.nanmedian(result.inputs))
        equilibrium = gain * reference + equilibrium_offset
        notes.append(f"平衡关系 y_eq=K*u+q，q=c/(1-sum(a))={equilibrium_offset:.6g}，"
                     f"在窗口输入中位数 u_ref={reference:.6g} 时，y_eq={equilibrium:.6g}。")
    if len(result.a) == 1 and 0 < result.a[0] < 1:
        pole = result.a[0]
        tau = -result.interval_ms / 1000.0 / math.log(pole)
        if pole >= STABLE_LIMIT - 1e-9:
            notes.append("警告：极点达到稳定约束边界，静态增益和平衡偏置对极小参数误差高度敏感，当前窗口无法可靠确定稳态参数。")
        elif tau < result.interval_ms / 1000.0:
            notes.append("警告：时间常数短于采样周期，当前采样无法可靠分辨这段快速动态。")
        if tau > (len(result.times)-1) * result.interval_ms / 1000.0:
            notes.append("警告：时间常数超过所选窗口长度，稳态增益与平衡偏置缺少长时数据约束。")
    return "\n".join(notes)
