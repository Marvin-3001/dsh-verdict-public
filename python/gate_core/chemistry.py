"""The numbers a judgement is made from. Pure functions, no network, no I/O.

Everything here answers a question of the form "compute X for this formula", never
"is X good enough". The second kind is what Jev is for, and it only works if the
first kind has already been done: a model asked to subtract two masses and divide
will produce a fluent wrong number, and that wrong number then supports a wrong
verdict.

So the split is strict. This module computes; the question asks whether the
computed value is acceptable in context. Every value returned here ends up in the
state as a stated fact and is quoted in the report, which is what makes a
judgement reproducible by a reader.

Data sources for the constants:

* monoisotopic masses are IUPAC/CIAAW isotopic masses, in daltons;
* natural abundances are IUPAC/CIAAW representative isotopic abundances, as used
  for theoretical isotope patterns in mass spectrometry.

**Intensities are relative to the monoisotopic peak, which is itself below 100 %.**
That is the standard definition and it matters: for a molecule with several chlorine
atoms the monoisotopic peak is a minority species, so ``M+1 / M`` is far below the
familiar "one 13C per carbon" rule of thumb. CH2Cl2, checked as a unit test, gives
M+1 = 1.1 % and M+2 = 10.8 % of M — not 6.4 % and 63 %.
"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

from .rounding import rounded

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

#: Mass of the proton, in daltons. Used for every positive-mode adduct.
PROTON_MASS = 1.007276466621

#: Mass of the electron, in daltons. An ion differs from its neutral by the charge.
ELECTRON_MASS = 0.00054857990907

#: Monoisotopic mass and representative natural abundance of every stable isotope
#: this plugin knows. A tuple is `(mass, natural abundance)`.
#:
#: Abundances are stored so that the **lightest** isotope comes first; the first
#: entry of each element is that element's monoisotopic (most abundant) isotope.
ISOTOPES: dict[str, tuple[tuple[float, float], ...]] = {
    "H": ((1.0078250319, 0.999885), (2.0141017779, 0.000115)),
    "C": ((12.0, 0.9893), (13.00335483507, 0.0107)),
    "N": ((14.0030740052, 0.99636), (15.0001088989, 0.00364)),
    "O": (
        (15.9949146221, 0.99757),
        (16.99913150, 0.00038),
        (17.9991604, 0.00205),
    ),
    "P": ((30.97376151, 1.0),),
    "S": (
        (31.97207069, 0.9499),
        (32.97145850, 0.0075),
        (33.96786683, 0.0425),
        (35.96708088, 0.0001),
    ),
    "F": ((18.99840320, 1.0),),
    "Cl": ((34.96885271, 0.7576), (36.96590260, 0.2424)),
    "Br": ((78.9183376, 0.5069), (80.9162906, 0.4931)),
    "I": ((126.904468, 1.0),),
    "Si": (
        (27.9769265327, 0.922297),
        (28.97649472, 0.046832),
        (29.97377022, 0.030872),
    ),
    "Na": ((22.98976928, 1.0),),
}

#: Element order used when a formula is rendered. Hill notation: C, then H, then
#: the rest alphabetically.
HILL_FIRST = "C"
HILL_SECOND = "H"

#: Adducts the enumeration source knows, as `(label, mass shift, charge)`.
#:
#: The shift is the mass **added to the neutral molecule** to form the ion. The
#: enumeration subtracts it, so a formula's neutral mass is recovered from an
#: observed precursor m/z.
#:
#: This is a list of *hypotheses*, not a decision: which one applies is exactly
#: what the judgement is asked about, so all of them are offered.
ADDUCTS: tuple[tuple[str, float, int], ...] = (
    #: A radical cation: what EI produces, which is the neutral molecule less one electron.
    #: Without this an EI acquisition cannot state its own ion, and every candidate's mass
    #: error is offset by a proton - 1.007 Da, which at m/z 78 is about 12900 ppm, so nothing
    #: could ever pass and the reason reported would be wrong.
    ("[M]+", -ELECTRON_MASS, 1),
    ("[M+H]+", PROTON_MASS, 1),
    ("[M+Na]+", 22.98976928 - ELECTRON_MASS, 1),
    #: NH4+ is N + 4H less one electron. Computed from :data:`ISOTOPES` so that it stays
    #: consistent with :func:`monoisotopic_mass`, which sums the same table: recovering a
    #: formula's neutral mass from its ammonium adduct is then exact rather than nearly so.
    (
        "[M+NH4]+",
        ISOTOPES["N"][0][0] + 4 * ISOTOPES["H"][0][0] - ELECTRON_MASS,
        1,
    ),
    ("[M+K]+", 38.96370649 - ELECTRON_MASS, 1),
    #: Deprotonation. The ion keeps the electron the departed proton did not take, so the
    #: shift is the proton's mass and not a hydrogen atom's.
    ("[M-H]-", -PROTON_MASS, -1),
)

#: Adducts the enumeration considers when the caller states none.
#:
#: One hypothesis, not all five. Enumerating every adduct at once multiplies the candidate set by
#: the number of hypotheses and admits compositions that only fit as a sodiated or potassiated
#: ion — for a precursor at m/z 185 that means neutrals near 162 Da, which is a different
#: molecule entirely. The adduct is a property of the acquisition, so it is stated rather than
#: guessed at; a caller that really does not know can pass several and accept the wider set.
DEFAULT_ENUMERATION_ADDUCTS: tuple[str, ...] = ("[M+H]+",)

#: Bounds used by the enumeration when nothing else is given. They are deliberately
#: permissive: a bound that is too tight silently removes the true formula, which is
#: the one failure mode that cannot be detected downstream.
DEFAULT_BOUNDS: dict[str, tuple[int, int]] = {
    "C": (1, 60),
    "H": (0, 120),
    "N": (0, 8),
    "O": (0, 20),
    "P": (0, 4),
    "S": (0, 4),
    "F": (0, 12),
    "Cl": (0, 6),
    "Br": (0, 4),
    "I": (0, 3),
    "Si": (0, 4),
    "Na": (0, 2),
}

#: Elements the enumeration treats as unconstrained-by-default in the M+2 sense.
#: Chlorine and bromine are where a double substitution dominates the isotope
#: pattern; including them in the M+2 bookkeeping is not optional.
DOUBLE_SUBSTITUTION_ELEMENTS = ("Cl", "Br")

#: Largest per-element count a caller may declare. Not a chemistry judgement: the mass budget
#: prunes the walk anyway. It exists so that a typo (``H: [0, 100000]``) is refused instead of
#: turning into a search that runs for minutes.
MAX_DECLARED_COUNT = 10_000

#: How far past the window the mass budget is allowed to run before a branch is cut, in daltons.
#:
#: The walk accumulates mass in element order, and floating-point addition is not associative, so
#: the same composition can weigh up to ~1e-13 Da apart depending on the order its elements were
#: added in. Without a margin, a branch whose *accumulated* mass overshot the edge by 1e-13 would
#: be pruned even though the composition's canonical mass (recomputed from the formula) is inside
#: the window — which would make membership a function of the walk order. The margin is 1e-9 Da:
#: four orders of magnitude above that noise and five below the narrowest useful window.
PRUNE_SLACK = 1e-9


class EnumerationBudgetExceeded(ValueError):
    """The composition walk hit its visit budget before it could finish.

    A ``ValueError`` subclass so every existing ``except ValueError`` keeps working, but a
    distinct type so the caller can say **"the search did not finish"** rather than *"no
    composition exists"* — the two are different facts and only one of them is an answer.
    """

    def __init__(
        self,
        message: str,
        *,
        neutral_mass: float,
        tolerance_ppm: float,
        max_combinations: int,
    ) -> None:
        super().__init__(message)
        self.neutral_mass = neutral_mass
        self.tolerance_ppm = tolerance_ppm
        self.max_combinations = max_combinations


def bounds_over_defaults(
    bounds: Mapping[str, Sequence[float]] | None,
) -> dict[str, tuple[int, int]]:
    """Overlay caller-supplied per-element counts on :data:`DEFAULT_BOUNDS`.

    **Override, never replace.** :func:`enumerate_formulas` takes a whole table and replaces the
    defaults; that is the wrong shape for a user-facing knob, because an element the caller
    forgets to mention would then leave the search entirely — and an element missing from the
    search silently drops the true formula, the one failure mode nothing downstream can detect.
    Overlaying makes a forgotten element *wider* than intended instead, whose worst case is a
    refusal that says so.

    Args:
        bounds: element symbol -> ``(min, max)`` counts. ``(0, 0)`` excludes an element.

    Returns:
        The full table: every default element, with the caller's ranges where given.

    Raises:
        ValueError: naming the element and the problem.
    """

    effective = dict(DEFAULT_BOUNDS)
    if bounds is None:
        return effective
    if isinstance(bounds, (str, bytes)) or not isinstance(bounds, Mapping):
        raise ValueError(
            f"`bounds` must be a mapping of element symbol to (min, max), got {type(bounds).__name__}"
        )
    unknown = sorted(symbol for symbol in bounds if symbol not in DEFAULT_BOUNDS)
    if unknown:
        raise ValueError(
            f"`bounds` names element(s) this enumeration does not consider: {unknown}. "
            f"Known: {sorted(DEFAULT_BOUNDS)}."
        )
    for symbol, value in bounds.items():
        if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
            raise ValueError(
                f"`bounds` for {symbol} must be a (min, max) pair, got {value!r}"
            )
        if len(value) != 2:
            raise ValueError(
                f"`bounds` for {symbol} must have exactly two entries (min, max), got {len(value)}"
            )
        counts: list[int] = []
        for label, number in zip(("min", "max"), value):
            if isinstance(number, bool):
                raise ValueError(f"`bounds` for {symbol}: {label} must be a whole number, got {number!r}")
            if isinstance(number, int):
                counts.append(number)
            elif isinstance(number, float) and number.is_integer():
                counts.append(int(number))
            else:
                raise ValueError(
                    f"`bounds` for {symbol}: {label} must be a whole number, got {number!r}"
                )
        low, high = counts
        if low < 0 or high < 0:
            raise ValueError(f"`bounds` for {symbol}: counts cannot be negative ({low}, {high})")
        if low > high:
            raise ValueError(f"`bounds` for {symbol}: min {low} is greater than max {high}")
        if high > MAX_DECLARED_COUNT:
            raise ValueError(
                f"`bounds` for {symbol}: max {high} is above the {MAX_DECLARED_COUNT} ceiling"
            )
        effective[symbol] = (low, high)
    return effective


def bounds_text(bounds: Mapping[str, tuple[int, int]]) -> str:
    """Render a bounds table as one compact, stable line: ``C1-60 H0-120 …``.

    One line rather than a nested mapping because this string is recorded in the state, the
    parameter snapshot and the report, and all three render it as a table cell.
    """

    return " ".join(f"{symbol}{low}-{high}" for symbol, (low, high) in bounds.items())

_FORMULA_TOKEN_RE = re.compile(r"([A-Z][a-z]?)(\d*)")
_FORMULA_STRIP_RE = re.compile(r"[\s,._]")
_MASS_DIGITS = 6


# --------------------------------------------------------------------------- #
# Formula parsing and rendering
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Formula:
    """An elemental composition.

    Parsing is deliberately strict about element symbols — an unknown symbol is an
    error rather than something to skip — because a silently dropped element turns
    into a wrong exact mass, and a wrong exact mass is indistinguishable from a
    real measurement disagreement downstream.
    """

    counts: tuple[tuple[str, int], ...]

    @classmethod
    def parse(cls, text: str) -> "Formula":
        """Parse a formula string such as ``C5H2Cl3N`` or ``C6H5Br``.

        Raises:
            ValueError: if a symbol is unknown, a count is not a positive integer,
                or the string contains no element at all.
        """

        stripped = _FORMULA_STRIP_RE.sub("", text)
        if not stripped:
            raise ValueError("an empty formula cannot be parsed")

        counts: dict[str, int] = {}
        position = 0
        for match in _FORMULA_TOKEN_RE.finditer(stripped):
            if match.start() != position:
                raise ValueError(
                    f"'{text}' is not a formula: unexpected text at position {position}"
                )
            position = match.end()
            symbol = match.group(1)
            digits = match.group(2)
            if symbol not in ISOTOPES:
                raise ValueError(f"'{text}' contains unknown element '{symbol}'")
            count = int(digits) if digits else 1
            if count <= 0:
                raise ValueError(f"'{text}' gives element '{symbol}' a count of {count}")
            counts[symbol] = counts.get(symbol, 0) + count

        if position != len(stripped):
            raise ValueError(f"'{text}' is not a formula: trailing text")
        if not counts:
            raise ValueError(f"'{text}' contains no element")

        return cls(tuple(sorted(counts.items())))

    @property
    def as_dict(self) -> dict[str, int]:
        return dict(self.counts)

    def __str__(self) -> str:
        """Render in Hill notation, which is what the report quotes."""

        counts = self.as_dict
        ordered: list[tuple[str, int]] = []
        if HILL_FIRST in counts:
            ordered.append((HILL_FIRST, counts[HILL_FIRST]))
        if HILL_SECOND in counts and HILL_SECOND != HILL_FIRST:
            ordered.append((HILL_SECOND, counts[HILL_SECOND]))
        for symbol in sorted(counts):
            if symbol in (HILL_FIRST, HILL_SECOND):
                continue
            ordered.append((symbol, counts[symbol]))
        return "".join(
            f"{symbol}{count if count != 1 else ''}" for symbol, count in ordered
        )


# --------------------------------------------------------------------------- #
# Masses
# --------------------------------------------------------------------------- #


def monoisotopic_mass(formula: Formula | str) -> float:
    """The neutral monoisotopic mass, in daltons.

    The monoisotopic mass uses the lightest isotope of every element, so it is the
    mass of the M+0 peak, not an average.
    """

    species = Formula.parse(formula) if isinstance(formula, str) else formula
    total = 0.0
    for symbol, count in species.counts:
        total += ISOTOPES[symbol][0][0] * count
    return total


def adduct_mass(label: str) -> tuple[float, int]:
    """Return ``(mass shift, charge)`` for an adduct label.

    Raises:
        ValueError: if the label is not one of :data:`ADDUCTS`.
    """

    for known, shift, charge in ADDUCTS:
        if known == label:
            return shift, charge
    raise ValueError(f"unknown adduct '{label}'; known: {[a[0] for a in ADDUCTS]}")


def neutral_mass_from_precursor(precursor_mz: float, adduct: str) -> float:
    """Recover the neutral monoisotopic mass implied by an observed precursor.

    ``precursor_mz`` is assumed to be the m/z of the ion formed by ``adduct`` at the
    charge that adduct carries. The electron mass is **not** added or subtracted
    here: the constants in :data:`ADDUCTS` are already the difference between the
    neutral molecule and the observed ion, which is what the enumeration needs.
    """

    shift, charge = adduct_mass(adduct)
    return precursor_mz * abs(charge) - shift


def mass_error_ppm(measured: float, theoretical: float) -> float:
    """Signed relative mass error, in parts per million.

    Positive means the measured mass is heavier than the theoretical one.
    """

    if theoretical == 0:
        raise ValueError("a theoretical mass of zero has no relative error")
    return (measured - theoretical) / theoretical * 1e6


# --------------------------------------------------------------------------- #
# Ring and double bond equivalent
# --------------------------------------------------------------------------- #


def rdbe(formula: Formula | str) -> float:
    """Ring-and-double-bond equivalent, also called double bond equivalent.

    Halogens and hydrogen count together; trivalent nitrogen and phosphorus add one
    to the hydrogen count:

        RDBE = C - (H + X)/2 + N/2 + 1

    where ``N`` here is the trivalent count (nitrogen plus phosphorus) and ``X`` is
    the halogen count. A value of 0.5 is meaningful for a radical ion; a negative
    value has no structure.
    """

    species = Formula.parse(formula) if isinstance(formula, str) else formula
    counts = species.as_dict
    carbon = counts.get("C", 0)
    hydrogen = counts.get("H", 0)
    halogens = sum(counts.get(symbol, 0) for symbol in ("F", "Cl", "Br", "I"))
    trivalent = counts.get("N", 0) + counts.get("P", 0)
    return carbon - (hydrogen + halogens) / 2 + trivalent / 2 + 1


# --------------------------------------------------------------------------- #
# Theoretical isotope pattern
# --------------------------------------------------------------------------- #


@dataclass
class IsotopePattern:
    """Theoretical isotope envelope of the first isotope peaks, as probabilities.

    ``m_plus_1`` is an **absolute probability**, not a ratio: it is the chance that one
    molecule of this composition lands one neutron above the monoisotopic peak. The
    values over ``envelope`` therefore sum to 1 (up to the truncation described on
    :func:`isotope_pattern`), so ``m_plus_1 = 0.064`` does **not** mean "M+1 is 6.4 %
    of M". The ratio that means that is ``m_plus_1 / envelope[0]``, and that is the
    form to compare against ``isotope_observed``, which is read off a peak list
    relative to the monoisotopic peak.

    ``m_plus_1`` and ``m_plus_2`` combine every composition that lands on that nominal
    mass shift: a single 13C, a single 37Cl, two 37Cl, and so on. That is deliberate —
    those contributions are real and a reader comparing against an observed envelope
    sees their sum.
    """

    m_plus_1: float
    m_plus_2: float
    #: Nominal mass shift to relative intensity, including 0 for the monoisotopic peak.
    envelope: dict[int, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, float]:
        """The pattern as absolute probabilities.

        This is the object's own view, and it is deliberately **not** the form to hand
        to a judgement: ``isotope_observed`` is read off a peak list relative to the
        monoisotopic peak, so the two are not on the same scale. Use
        :meth:`as_observed_ratios` for that comparison.
        """

        return {"m_plus_1": self.m_plus_1, "m_plus_2": self.m_plus_2}

    def as_observed_ratios(self) -> dict[str, float]:
        """``m_plus_1 / envelope[0]`` and ``m_plus_2 / envelope[0]``.

        The form :func:`gate_core.candidates.observed_isotope_from_peaks` returns: both
        sides are then measured against the monoisotopic peak, which is the only way a
        model can be asked whether they agree. Handing it the absolute probabilities
        instead inflates every apparent mismatch by ``1 / P(M+0)`` — a factor that
        depends only on the formula, and therefore differs from candidate to candidate.
        """

        monoisotopic = self.envelope.get(0, 0.0)
        if monoisotopic <= 0.0:
            # No monoisotopic share to divide by: return the numbers rather than invent one.
            return self.as_dict()
        return {
            "m_plus_1": self.m_plus_1 / monoisotopic,
            "m_plus_2": self.m_plus_2 / monoisotopic,
        }


def isotope_pattern(
    formula: Formula | str, max_shift: int = 4, max_substitutions: int | None = None
) -> IsotopePattern:
    """Compute the theoretical isotope envelope up to ``max_shift`` neutrons.

    Each element is expanded into one option per **subset of its heavy isotopes**: the
    empty subset (all atoms monoisotopic) plus, for every isotope combination whose
    total neutron cost is within ``max_shift``, the multinomial weight of choosing
    exactly those isotope counts among the element's atoms. The per-element options
    are then combined, and combinations are bucketed by their nominal mass shift.

    Enumerating subsets rather than "k heavy atoms of this element" is what makes
    sulfur correct. 33S costs one neutron and 34S costs two, and they are different
    isotopes: a single 34S produces an M+2 peak, which no "one heavy atom of sulfur"
    term can express. The same distinction matters for oxygen (17O and 18O) and for
    silicon.

    Args:
        formula: the composition, as a string or an already parsed :class:`Formula`.
        max_shift: how many neutrons deep to go. The default of 4 covers the M+4 peak
            a dihalogenated compound needs; raise it for a molecule with many
            chlorines or bromines.
        max_substitutions: how many atoms of one element may carry a heavy isotope at
            once. Defaults to ``max_shift``. It is a **ceiling, not a scaling factor**:
            it decides which choices exist, and never how they are weighted. What it
            truncates is the tail on ``M+3`` and above, so it does not move
            ``m_plus_1 / envelope[0]`` or ``m_plus_2 / envelope[0]`` at all (measured:
            unchanged from ``max_substitutions=1`` to ``200`` on C8H10N4O2 and
            C60H122O6); it only decides how much of the envelope's total weight is
            accounted for. Pass a larger value when the sum over the envelope has to
            close, as in the unit test that checks it.

    Raises:
        ValueError: if the number of combinations would be unreasonable, which happens
            only for formulas far outside any real acquisition.
    """

    species = Formula.parse(formula) if isinstance(formula, str) else formula
    substitutions = max_shift if max_substitutions is None else max_substitutions
    if substitutions < 1:
        raise ValueError("max_substitutions must be at least 1")
    options = _isotope_options(species, max_shift, substitutions)

    combinations = 1
    for _symbol, element_options in options:
        combinations *= len(element_options)
    if combinations > 200_000:
        raise ValueError(
            f"the isotope enumeration for {species} would need {combinations} combinations"
        )

    envelope: dict[int, float] = {}
    for choice in itertools.product(*(element_options for _s, element_options in options)):
        total_shift = 0
        probability = 1.0
        for (shift, weight), (_symbol, _element_options) in zip(choice, options):
            total_shift += shift
            probability *= weight
        if total_shift > max_shift or probability == 0.0:
            continue
        envelope[total_shift] = envelope.get(total_shift, 0.0) + probability

    return IsotopePattern(
        m_plus_1=envelope.get(1, 0.0),
        m_plus_2=envelope.get(2, 0.0),
        envelope={shift: value for shift, value in sorted(envelope.items())},
    )


def _isotope_options(
    species: Formula, max_shift: int, max_substitutions: int
) -> list[tuple[str, list[tuple[int, float]]]]:
    """Every isotope-subset choice of every element, as ``(shift, weight)`` options.

    For an element with ``n`` atoms, a choice is a vector of counts over its heavy
    isotopes: how many atoms carry each one. The remaining atoms keep the
    monoisotopic isotope. Its weight is the multinomial coefficient times the
    abundance of every isotope raised to its count, and its shift is the sum of each
    isotope's neutron cost times its count.

    Only choices within ``max_shift`` neutrons are kept, and at most
    ``max_substitutions`` atoms of an element may carry a heavy isotope. That second
    cap is a truncation, not a law of nature — it exists so a 113-hydrogen chain does
    not multiply the combination count by 114 — and it is therefore a parameter rather
    than a hidden constant. It gates **which** choices are enumerated only; the weight
    of each choice is the full multinomial weight over all ``n`` atoms, so a choice is
    never down-scaled by the cap. Dropping that distinction is what made M+1 too small.
    """

    result: list[tuple[str, list[tuple[int, float]]]] = []
    for symbol, count in species.counts:
        isotopes = ISOTOPES[symbol]
        monoisotopic_abundance = isotopes[0][1]

        if len(isotopes) == 1:
            # One stable isotope: the element can only scale the M+0 peak.
            result.append((symbol, [(0, monoisotopic_abundance ** count)]))
            continue

        heavy = [
            (round(mass - isotopes[0][0]), abundance)
            for mass, abundance in isotopes[1:]
            if round(mass - isotopes[0][0]) <= max_shift
        ]
        if not heavy:
            result.append((symbol, [(0, monoisotopic_abundance ** count)]))
            continue

        substitution_cap = min(count, max_substitutions)
        element_options: list[tuple[int, float]] = []

        def walk(index: int, used: int, shift: int, weight: float) -> None:
            if index == len(heavy):
                remaining = count - used
                element_options.append(
                    (shift, weight * monoisotopic_abundance ** remaining)
                )
                return
            isotope_shift, isotope_abundance = heavy[index]
            for taken in range(0, substitution_cap - used + 1):
                next_shift = shift + isotope_shift * taken
                if next_shift > max_shift:
                    break
                walk(
                    index + 1,
                    used + taken,
                    next_shift,
                    weight
                    # The binomial's ``n`` is the atoms of this element still unassigned,
                    # not ``substitution_cap - used``: the multinomial weight of a choice
                    # asks how many ways the remaining atoms can be split, and the cap is
                    # only a ceiling on how many may carry a heavy isotope. Using the
                    # capped count here under-counts every substitution and shrinks M+1
                    # by n / min(n, cap) — 14.7x on C60H122O6.
                    * _binomial(count - used, taken)
                    * isotope_abundance ** taken,
                )

        walk(0, 0, 0, 1.0)
        result.append((symbol, element_options))
    return result


def _binomial(n: int, k: int) -> int:
    """``n choose k`` for the small integers this module deals with."""

    if k < 0 or k > n:
        return 0
    result = 1
    for step in range(1, k + 1):
        result = result * (n - step + 1) // step
    return result


# --------------------------------------------------------------------------- #
# Enumeration
# --------------------------------------------------------------------------- #


@dataclass
class EnumeratedFormula:
    """One candidate elemental composition, with the numbers already computed."""

    formula: str
    neutral_mass: float
    rdbe: float
    isotope: IsotopePattern
    #: Per adduct hypothesis: the mass error in ppm implied for that hypothesis.
    mass_error_ppm_by_adduct: dict[str, float]

    def as_dict(self) -> dict[str, object]:
        """The enumerated formula as a plain dict.

        ``isotope_theory`` is expressed the way the state expresses it — relative to the
        monoisotopic peak — so the same key name cannot mean two different things
        depending on who serialised it. :meth:`IsotopePattern.as_dict` is the absolute
        form and is not comparable against ``isotope_observed``.
        """

        return {
            "formula": self.formula,
            "neutral_mass": rounded(self.neutral_mass, _MASS_DIGITS),
            "rdbe": rounded(self.rdbe, 2),
            "isotope_theory": self.isotope.as_observed_ratios(),
            "mass_error_ppm_by_adduct": {
                label: rounded(value, 2)
                for label, value in self.mass_error_ppm_by_adduct.items()
            },
        }


def enumerate_formulas(
    neutral_mass: float,
    tolerance_ppm: float,
    *,
    bounds: Mapping[str, tuple[int, int]] | None = None,
    elements: Sequence[str] | None = None,
    require_integer_rdbe: bool = False,
    rdbe_min: float = -0.5,
    rdbe_max: float = 40.0,
    max_combinations: int = 5_000_000,
    stats: dict[str, object] | None = None,
) -> list[EnumeratedFormula]:
    """Enumerate elemental compositions within a mass tolerance of a neutral mass.

    The search is a bounded depth-first walk over element counts, pruned by the mass
    budget, so it never explores a vector that cannot fit. Every surviving candidate
    already carries its RDBE and theoretical isotope pattern.

    **The walk order is a cost, not a result.** With no ``elements`` given, elements are
    visited heaviest first: that keeps the branching small near the root and pushes the wide
    ranges (C, H) to the deepest level, where the mass ceiling has already pruned most
    branches. On the default table at 5 ppm this is worth a factor of ~3 in visited nodes
    (194 Da: 2.30 M → 0.74 M). Which leaves exist does not depend on the order, and the mass
    recorded on a candidate is recomputed from its formula rather than accumulated along the
    walk, so two orders produce **bit-identical** candidates.

    Args:
        neutral_mass: the target neutral monoisotopic mass, in daltons.
        tolerance_ppm: the half-width of the accepted window, in ppm. This is the
            acquisition's mass accuracy, not a value to invent: enumerating from a
            unit-resolution mass is meaningless because the window then admits
            hundreds of compositions.
        bounds: per-element ``(min, max)`` counts. Defaults to :data:`DEFAULT_BOUNDS`.
        elements: which elements to consider, in a fixed order. Defaults to the bounded
            elements, heaviest first; passing it fixes the order, which changes only the
            cost of the walk.
        require_integer_rdbe: keep only compositions whose RDBE is (near) a whole
            number, which is true of closed-shell neutrals.
        rdbe_min, rdbe_max: the accepted RDBE window.
        max_combinations: refuse rather than run for a very long time.
        stats: optional mapping filled in with the counters of this walk:
            ``combinations_visited``, ``max_combinations``, ``compositions_in_window``
            (before any chemistry filter), ``dropped_by_rdbe_window``,
            ``dropped_by_integer_rdbe``, ``kept``, ``rdbe_window`` and ``element_order``.
            Diagnostic only: nothing reads it back, and it is left untouched when the walk
            raises.

    Returns:
        Candidates sorted by absolute mass error, ascending.

    Raises:
        EnumerationBudgetExceeded: if the walk hits ``max_combinations``. This is a
            ``ValueError`` subclass, and it means **nothing was established**, not that
            the window is empty.
        ValueError: if the target mass or tolerance is not usable.
    """

    if neutral_mass <= 0:
        raise ValueError(f"a neutral mass of {neutral_mass} cannot be enumerated")
    if tolerance_ppm <= 0:
        raise ValueError(
            f"a tolerance of {tolerance_ppm} ppm cannot be enumerated; the acquisition's "
            "mass accuracy must be stated"
        )

    limits = dict(bounds) if bounds is not None else dict(DEFAULT_BOUNDS)
    # An element whose maximum is 0 can contribute no atoms, so it can neither add a composition
    # nor change one — but the walk still visits a node for it at every level, and with twelve
    # elements that overhead is a factor of several. Dropping it is exact, not an approximation,
    # and it is what makes `(0, 0)` mean "exclude this element" in cost as well as in chemistry.
    #
    # The order decides *how much of the tree is walked*, never which leaves exist: a leaf is
    # accepted or rejected by its own composition. Elements are therefore visited **heaviest
    # first**, which puts the narrow ranges (I 0-3, Br 0-4, Cl 0-6 …) near the root and pushes
    # the wide ones (C 61 values, H 121 values) to the deepest level, where the mass ceiling has
    # already removed most branches. Measured on the default table at 5 ppm: 2.30 M → 0.74 M
    # nodes at 194 Da, 5.83 M → 2.05 M at 224 Da. A caller that passes ``elements`` keeps its
    # own order: there the order is part of the request, not an optimisation.
    order = (
        list(elements)
        if elements is not None
        else sorted(
            (symbol for symbol in limits if limits[symbol][1] > 0),
            key=lambda symbol: -ISOTOPES[symbol][0][0],
        )
    )
    for symbol in order:
        if symbol not in limits:
            raise ValueError(f"element '{symbol}' has no bounds")
        if symbol not in ISOTOPES:
            raise ValueError(f"element '{symbol}' has no isotope data")

    window = neutral_mass * tolerance_ppm * 1e-6
    low_mass = neutral_mass - window
    high_mass = neutral_mass + window
    #: The pruning ceiling, computed once: the walk adds a node per comparison, so the margin is
    #: folded in here rather than added on every visit.
    high_limit = high_mass + PRUNE_SLACK

    #: Monoisotopic mass per element, used for the mass-budget pruning.
    monoisotopic = {symbol: ISOTOPES[symbol][0][0] for symbol in order}

    # The walk below prunes by mass, so the number of vectors it actually visits is
    # far smaller than a product of per-element ranges suggests. It is therefore
    # visited first and judged afterwards, rather than pre-counted: a pre-count that
    # multiplies ranges over-estimates by orders of magnitude and would refuse a
    # search that finishes in milliseconds.
    #
    # The counters are what make the *successful* path interpretable: a composition
    # inside the window that no chemistry filter removed is a candidate, and one that a
    # filter removed is not. Without them, "19 candidates" reads as "19 compositions
    # exist", which is how a filtered view turns into a confident incomplete answer.
    results: list[EnumeratedFormula] = []
    counts: dict[str, int] = {}
    visited = 0
    in_window = 0
    dropped_rdbe = 0
    dropped_integer = 0
    kept = 0

    def walk(index: int, mass: float) -> None:
        nonlocal visited, in_window, dropped_rdbe, dropped_integer, kept
        visited += 1
        if visited > max_combinations:
            raise EnumerationBudgetExceeded(
                f"enumerating within {tolerance_ppm} ppm of {neutral_mass} visited more than "
                f"{max_combinations} partial compositions without finishing",
                neutral_mass=neutral_mass,
                tolerance_ppm=tolerance_ppm,
                max_combinations=max_combinations,
            )
        if mass > high_limit:
            return
        if index == len(order):
            # Cheap rejection first: most complete vectors are far below the window, and building
            # a Formula for each of them cost more than the walk itself. The margin on this side
            # matches the one above, so a leaf whose accumulated mass is a hair under the edge is
            # still examined against its canonical mass.
            if mass < low_mass - PRUNE_SLACK:
                return
            species = Formula(tuple(sorted(counts.items())))
            # The mass is recomputed from the formula, in the formula's own (alphabetical) order,
            # rather than taken from the running total. The running total depends on the order in
            # which the elements were added — floating-point addition is not associative — so
            # taking it would make the recorded number, and membership at the very edge, a
            # function of the walk order. Recomputed, both are a function of the composition.
            exact_mass = monoisotopic_mass(species)
            if exact_mass < low_mass or exact_mass > high_mass:
                return
            in_window += 1
            value = rdbe(species)
            if value < rdbe_min or value > rdbe_max:
                dropped_rdbe += 1
                return
            if require_integer_rdbe and abs(value - round(value)) > 0.01:
                dropped_integer += 1
                return
            kept += 1
            pattern = isotope_pattern(species)
            results.append(
                EnumeratedFormula(
                    formula=str(species),
                    neutral_mass=exact_mass,
                    rdbe=value,
                    isotope=pattern,
                    mass_error_ppm_by_adduct={},
                )
            )
            return

        symbol = order[index]
        low, high = limits[symbol]
        element_mass = monoisotopic[symbol]
        for count in range(low, high + 1):
            next_mass = mass + element_mass * count
            # The margin keeps the branch alive a little past the edge: the leaf decides with the
            # canonical mass, so cutting here on the accumulated one would let the walk order
            # decide membership. See PRUNE_SLACK.
            if next_mass > high_mass + PRUNE_SLACK:
                break
            if count > 0:
                counts[symbol] = count
            walk(index + 1, next_mass)
        counts.pop(symbol, None)

    walk(0, 0.0)

    if len(results) > max_combinations:
        raise EnumerationBudgetExceeded(
            f"enumerating within {tolerance_ppm} ppm of {neutral_mass} produced "
            f"{len(results)} compositions, more than the {max_combinations} budget",
            neutral_mass=neutral_mass,
            tolerance_ppm=tolerance_ppm,
            max_combinations=max_combinations,
        )

    if stats is not None:
        stats.update(
            {
                "combinations_visited": visited,
                "max_combinations": max_combinations,
                "compositions_in_window": in_window,
                "dropped_by_rdbe_window": dropped_rdbe,
                "dropped_by_integer_rdbe": dropped_integer,
                "kept": kept,
                "rdbe_window": [float(rdbe_min), float(rdbe_max)],
                # The visit count is a fact about *this* order, so record the order beside it:
                # without it the same input's count cannot be compared across versions.
                "element_order": list(order),
            }
        )

    # Sort by the closest fit to the target, so the ordering rule downstream has a
    # deterministic input even before any adduct is applied.
    results.sort(key=lambda candidate: abs(candidate.neutral_mass - neutral_mass))
    return results


def enumerate_from_precursor(
    precursor_mz: float,
    precision_ppm: float,
    *,
    adducts: Iterable[str] | None = None,
    bounds: Mapping[str, tuple[int, int]] | None = None,
    require_integer_rdbe: bool = False,
    stats: dict[str, object] | None = None,
) -> list[EnumeratedFormula]:
    """Enumerate compositions consistent with an observed precursor m/z.

    Every adduct in ``adducts`` is treated as a hypothesis and enumerated
    separately; a composition reachable through several hypotheses is reported once,
    carrying the mass error implied by each. Which hypothesis actually applies is
    part of what the judgement is asked to weigh, so it is never chosen here.

    Args:
        precursor_mz: observed precursor m/z.
        precision_ppm: the acquisition's mass accuracy.
        adducts: adduct hypotheses; defaults to every adduct known.
        bounds: per-element ``(min, max)`` counts, a whole table (see
            :func:`enumerate_formulas`; :func:`bounds_over_defaults` builds an overlay).
        require_integer_rdbe: keep only compositions whose RDBE is a whole number.
        stats: optional diagnostics. With **one** hypothesis it records the walk's
            counters (see :func:`enumerate_formulas`); with several, the parameters are
            recorded but the counts are withheld, because one composition reachable
            through two hypotheses would be counted twice.

    Returns:
        Candidates whose best (smallest absolute) mass error comes first.

    Raises:
        ValueError: if ``precursor_mz`` or ``precision_ppm`` is unusable.
    """

    if precursor_mz <= 0:
        raise ValueError(f"a precursor m/z of {precursor_mz} cannot be enumerated")
    if precision_ppm <= 0:
        raise ValueError(
            "a mass accuracy in ppm is required to enumerate from a precursor; "
            "unit-resolution data cannot constrain an elemental composition"
        )

    labels = list(adducts) if adducts is not None else [entry[0] for entry in ADDUCTS]
    #: Best distance to the target of the hypothesis that produced each candidate.
    best_distance: dict[str, float] = {}
    merged: dict[str, EnumeratedFormula] = {}
    frames: list[dict[str, object]] = []
    for label in labels:
        target = neutral_mass_from_precursor(precursor_mz, label)
        frame: dict[str, object] = {}
        for candidate in enumerate_formulas(
            target,
            precision_ppm,
            bounds=bounds,
            require_integer_rdbe=require_integer_rdbe,
            stats=frame,
        ):
            distance = abs(candidate.neutral_mass - target)
            previous = best_distance.get(candidate.formula)
            # A composition reachable through two hypotheses is kept once, from the
            # hypothesis that explains it most closely. That choice is bookkeeping,
            # not a decision about which adduct applies: every hypothesis's error is
            # reported on the candidate afterwards.
            if previous is None or distance < previous:
                best_distance[candidate.formula] = distance
                merged[candidate.formula] = candidate
        frames.append(frame)

    if stats is not None:
        stats["adduct_hypotheses"] = list(labels)
        stats["combinations_visited"] = sum(
            int(frame.get("combinations_visited") or 0) for frame in frames
        )
        if frames:
            stats["max_combinations"] = frames[0].get("max_combinations")
            stats["rdbe_window"] = frames[0].get("rdbe_window")
            stats["element_order"] = frames[0].get("element_order")
        if len(frames) == 1:
            for key in (
                "compositions_in_window",
                "dropped_by_rdbe_window",
                "dropped_by_integer_rdbe",
                "kept",
            ):
                stats[key] = frames[0].get(key)
        else:
            # Summing per-hypothesis counts would count one composition twice; withholding
            # them is the honest option, and the hypotheses are still named.
            stats["counts_withheld"] = (
                "more than one adduct hypothesis was enumerated, so a composition reachable "
                "through two of them would be counted twice"
            )

    for candidate in merged.values():
        errors: dict[str, float] = {}
        for label in labels:
            target = neutral_mass_from_precursor(precursor_mz, label)
            errors[label] = mass_error_ppm(candidate.neutral_mass, target)
        candidate.mass_error_ppm_by_adduct = errors

    ordered = sorted(
        merged.values(),
        key=lambda candidate: min(abs(value) for value in candidate.mass_error_ppm_by_adduct.values()),
    )
    return ordered
