"""Presentation-only factoring and typesetting of the identified model."""

import math
from dataclasses import dataclass

SUPERSCRIPT_DIGITS = str.maketrans("-0123456789", "⁻⁰¹²³⁴⁵⁶⁷⁸⁹")

@dataclass(frozen=True)
class Factors:
    origin: int
    real_times: tuple[float, ...]
    pairs: tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class PhysicalModel:
    gain: float
    zeros: Factors
    poles: Factors
    delay: float

    @property
    def has_static_gain(self):
        return not self.poles.origin


@dataclass(frozen=True)
class ModelFormulas:
    continuous: str
    discrete: str
    equation: str
    summary: str
    physical_values: str


def one_decimal(value):
    if not math.isfinite(value):
        return "—"
    if value and (abs(value) < 0.1 or abs(value) >= 10000):
        coefficient, exponent = f"{value:.1e}".split("e")
        superscript = str(int(exponent)).translate(SUPERSCRIPT_DIGITS)
        return f"{coefficient}×10{superscript}"
    return f"{value:.1f}"


def three_significant(value):
    if not math.isfinite(value):
        return "—"
    if value == 0:
        return "0.00"
    coefficient, exponent_text = f"{value:.2e}".split("e")
    exponent = int(exponent_text)
    if -3 <= exponent <= 2:
        return f"{value:.{2 - exponent}f}"
    return f"{coefficient}×10{str(exponent).translate(SUPERSCRIPT_DIGITS)}"


def tex_number(value, keep_near_one=False):
    if keep_near_one and 0 < abs(value - 1) < 0.05:
        delta = value - 1
        op = "+" if delta > 0 else "-"
        return rf"\left(1.0{op}{tex_number(abs(delta))}\right)"
    if value and (abs(value) < 0.1 or abs(value) >= 10000):
        coefficient, exponent = f"{value:.1e}".split("e")
        return rf"{coefficient}\times 10^{{{int(exponent)}}}"
    return f"{value:.1f}"


def tex_polynomial(coefficients, symbols, near_one=()):
    terms = []
    for index, (coefficient, symbol) in enumerate(zip(coefficients, symbols)):
        if coefficient == 0:
            continue
        sign = "-" if coefficient < 0 else "+" if terms else ""
        number = "1" if index in near_one and abs(coefficient) == 1 else tex_number(
            abs(coefficient), keep_near_one=index in near_one
        )
        terms.append(sign + number + (rf"\,{symbol}" if symbol else ""))
    return "".join(terms) or "0"


def factor(coefficients):
    import numpy as np

    coefficients = np.trim_zeros(np.asarray(coefficients, dtype=float), "f")
    if not len(coefficients):
        return 0.0, Factors(0, (), ())
    dc_polynomial = np.trim_zeros(coefficients, "b")
    origin = len(coefficients) - len(dc_polynomial)
    real_times = []
    pairs = []
    for root in np.roots(dc_polynomial):
        if root.imag == 0:
            real_times.append(float(-1 / root.real))
        elif root.imag > 0:
            magnitude = abs(root)
            pairs.append((float(1 / magnitude), float(-root.real / magnitude)))
    return float(dc_polynomial[-1]), Factors(
        origin, tuple(sorted(real_times, key=abs, reverse=True)),
        tuple(sorted(pairs, key=lambda pair: pair[0], reverse=True))
    )


def physical_model(continuous):
    numerator, zeros = factor(continuous.numerator)
    denominator, poles = factor(continuous.denominator)
    return PhysicalModel(numerator / denominator, zeros, poles, continuous.delay_s)


def factor_tex(factors):
    pieces = []
    if factors.origin:
        pieces.append("s" if factors.origin == 1 else rf"s^{{{factors.origin}}}")
    pieces.extend(rf"({tex_number(time)}s+1)" for time in factors.real_times)
    for time, damping in factors.pairs:
        argument = rf"({tex_number(time)}s)"
        if damping:
            sign = "+" if damping > 0 else "-"
            term = rf"{sign}2\,({tex_number(abs(damping))})\,{argument}"
        else:
            term = ""
        pieces.append(rf"\left[{argument}^2{term}+1\right]")
    return r"\,".join(pieces)


def physical_tex(model):
    numerator = tex_number(model.gain)
    if model.delay:
        exponent = "s" if model.delay == 1.0 else f"{tex_number(model.delay)}s"
        numerator += rf"\,e^{{-{exponent}}}"
    zeros = factor_tex(model.zeros)
    if zeros:
        numerator += r"\," + zeros
    denominator = factor_tex(model.poles)
    if denominator:
        return rf"G(s)=\frac{{{numerator}}}{{{denominator}}}"
    return "G(s)=" + numerator


def describe_physics(model, display):
    fmt = one_decimal if display else lambda n: f"{n:.15g}"
    true_dc = model.has_static_gain
    gain_title = "静态增益" if true_dc and not model.zeros.origin else "增益系数"
    parts = [
        f"{gain_title} K = {fmt(model.gain)}",
        f"纯滞后 L = {fmt(model.delay)} s",
    ]
    if model.poles.real_times:
        times = "、".join(fmt(item) for item in model.poles.real_times)
        parts.insert(1, f"极点时间常数 T = {times} s")
    if model.poles.pairs:
        values = "、".join(f"({fmt(time)} s, ζ={fmt(damping)})" for time, damping in model.poles.pairs)
        parts.append(f"共轭极点 (Tₙ, ζ) = {values}")
    if model.zeros.real_times:
        times = "、".join(fmt(item) for item in model.zeros.real_times)
        parts.append(f"零点时间常数 Tz = {times} s")
    if model.zeros.pairs:
        values = "、".join(f"({fmt(time)} s, ζ={fmt(damping)})" for time, damping in model.zeros.pairs)
        parts.append(f"共轭零点 (Tₙ, ζ) = {values}")
    if model.poles.origin:
        parts.append(f"原点极点 {model.poles.origin} 个")
    if model.zeros.origin:
        parts.append(f"原点零点 {model.zeros.origin} 个")
        if true_dc:
            parts.append(f"直流增益 {fmt(0)}")
    return "   ·   ".join(parts)


def model_formulas(result):
    a, b = result.a, result.b
    order = len(a)
    delay = result.delay
    one_preserved = range(order)
    y = [rf"y_{{k-{i}}}" for i in range(1, order + 1)]
    x = [rf"x_{{k-{index}}}" for index in range(delay + 1, delay + len(b) + 1)]
    equation = "y_k=" + tex_polynomial([*a, *b, result.c], [*y, *x, ""], one_preserved)
    numerator = tex_polynomial(b, [rf"z^{{-{i}}}" for i in range(1, len(b) + 1)])
    denominator = tex_polynomial([1.0, *(-a)], ["", *[rf"z^{{-{i}}}" for i in range(1, order + 1)]],
                                 range(order + 1))
    discrete_delay = rf"z^{{-{delay}}}\," if delay else ""
    discrete = rf"G(z)={discrete_delay}\frac{{{numerator}}}{{{denominator}}}"
    if result.continuous is None:
        return ModelFormulas("", discrete, equation, result.zoh_issue, "")
    physical = physical_model(result.continuous)
    return ModelFormulas(physical_tex(physical), discrete, equation, describe_physics(physical, True),
                         describe_physics(physical, False))


def render_formula(formula, scale):
    """Produce PNG bytes in the worker. Tk image creation stays on the UI thread."""
    from io import BytesIO
    from matplotlib import rc_context
    from matplotlib.font_manager import FontProperties
    from matplotlib.mathtext import math_to_image
    data = BytesIO()
    with rc_context({"mathtext.fontset": "stix", "savefig.transparent": True}):
        math_to_image("$" + formula + "$", data, prop=FontProperties(size=27),
                      dpi=round(96 * scale), format="png", color="#183C50")
    return data.getvalue()
