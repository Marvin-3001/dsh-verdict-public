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

* the element table — isotope masses, natural abundances and conventional atomic weights
  — is read from RDKit (:mod:`gate_core.elements`), lazily; the values are IUPAC/CIAAW data;
* the monoisotopic isotope is the most abundant one (IUPAC), and the isotope envelope
  therefore allows negative shifts;
* natural abundances are IUPAC/CIAAW representative isotopic abundances, as used for
  theoretical isotope patterns in mass spectrometry.

**Intensities are relative to the monoisotopic peak, which is itself below 100 %.**
That is the standard definition and it matters: for a molecule with several chlorine
atoms the monoisotopic peak is a minority species, so ``M+1 / M`` is far below the
familiar "one 13C per carbon" rule of thumb. CH2Cl2, checked as a unit test, gives
M+1 = 1.1 % and M+2 = 10.8 % of M — not 6.4 % and 63 %.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

from .elements import (
    ATOMIC_WEIGHTS,
    ISOTOPES,
    MONOISOTOPIC_ISOTOPES,
    MONOISOTOPIC_MASS,
    ChemistryUnavailable,
    has_atomic_weight,
    has_isotope_data,
    toolkit_version,
)
from .formula_syntax import Component, Formula, FormulaSyntaxError, ParseNote, hill_formula
from .rounding import rounded

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

#: Identifies the chemistry rules a number was produced with.
#:
#: The marker was introduced with the recursive-descent parser (version 2); archives
#: written before it carry no marker, which is how a reader tells an old state from one
#: produced here. It covers the parsing rules, the RDBE applicability rule and the
#: mass/RDBE conventions together, because those are what make two runs of the same
#: input comparable.
CHEMISTRY_RULES = "gate-chemistry/2"

#: Mass of the proton, in daltons. Used for every positive-mode adduct.
PROTON_MASS = 1.007276466621

#: Mass of the electron, in daltons. An ion differs from its neutral by the charge.
ELECTRON_MASS = 0.00054857990907

#: Monoisotopic masses of nitrogen and hydrogen, used only to derive the ammonium
#: adduct's shift. Literal values rather than a lookup so importing this module does not
#: require the chemistry toolkit; they are the values the toolkit reports for the
#: monoisotopic isotope, so the adduct shift agrees with :func:`monoisotopic_mass` exactly.
NITROGEN_MONOISOTOPIC = 14.003074
HYDROGEN_MONOISOTOPIC = 1.007825032

#: The isotope table and the conventional atomic weights live in
#: :mod:`gate_core.elements`; the formula grammar and its Hill rendering live in
#: :mod:`gate_core.formula_syntax`. Both are re-exported here because this module is the
#: one the rest of the plugin imports, and splitting the call sites over three modules
#: would make the constants harder to find without making them easier to use.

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
    #: NH4+ is N + 4H less one electron. Computed from the monoisotopic masses above so
    #: that it stays consistent with :func:`monoisotopic_mass`, which sums the same
    #: isotope the table selects: recovering a formula's neutral mass from its ammonium
    #: adduct is then exact rather than nearly so.
    (
        "[M+NH4]+",
        NITROGEN_MONOISOTOPIC + 4 * HYDROGEN_MONOISOTOPIC - ELECTRON_MASS,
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

_MASS_DIGITS = 6


# --------------------------------------------------------------------------- #
# Masses
# --------------------------------------------------------------------------- #


def monoisotopic_mass(formula: Formula | str) -> float:
    """The **neutral** monoisotopic mass, in daltons.

    The monoisotopic mass is the mass of the molecule built from each element's **most
    abundant** isotope — the IUPAC definition, not "the lightest isotope of each element".
    For the organic elements the two coincide; for iron they do not (54Fe 5.8 % is lighter,
    monoisotopic 56Fe 91.8 %), and the distinction decides the answer.

    For an ion this is the mass of the neutral molecule the ion was made from, which is
    the quantity a precursor-derived neutral target is compared against; the ion's own
    mass is :func:`ion_monoisotopic_mass`.
    """

    species = Formula.parse(formula) if isinstance(formula, str) else formula
    total = 0.0
    for symbol, count in species.counts:
        total += MONOISOTOPIC_MASS[symbol] * count
    return total


def ion_monoisotopic_mass(formula: Formula | str) -> float:
    """The ion's monoisotopic mass: the neutral composition less its charge in electrons.

    The difference is one electron mass per unit charge — 0.000549 Da, which at m/z 228
    is 2.4 ppm and therefore above a 5 ppm window's worth of slack. It is the difference
    between "the mass of C13H26NO2" and "the m/z of [C13H26NO2]+".
    """

    species = Formula.parse(formula) if isinstance(formula, str) else formula
    return monoisotopic_mass(species) - species.charge * ELECTRON_MASS


def average_mass(formula: Formula | str) -> float:
    """The conventional average mass, in daltons.

    This is the IUPAC/CIAAW atomic weight sum, not an abundance-weighted mean over
    :data:`ISOTOPES`. The two differ (aspirin: 180.159 versus 180.157769), and the
    conventional weight is the one a chemistry reference gives for the same formula, so
    reporting the other would look like a disagreement between two tools.
    """

    species = Formula.parse(formula) if isinstance(formula, str) else formula
    total = 0.0
    for symbol, count in species.counts:
        if not has_atomic_weight(symbol):  # pragma: no cover - every massable element has one
            raise ValueError(f"no average atomic weight is tabulated for '{symbol}'")
        total += ATOMIC_WEIGHTS[symbol] * count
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


#: Elements whose valence makes the standard ring-and-double-bond equivalent well
#: defined.
#:
#: Silicon is in, with the same contribution as carbon: both are tetravalent, so the
#: standard formula holds for a silane exactly as it does for a hydrocarbon. Leaving it
#: out would be worse than a missing value — the walk in :func:`enumerate_formulas`
#: filters on RDBE, and a silicon composition would have been dropped as "impossible".
#:
#: Phosphorus is in too, counted as trivalent. That is a **convention, not a fact**: a
#: pentavalent phosphate reads as one unsaturation more if P=O is drawn as a double bond.
#: The reason to keep it is that organophosphates are inside this plugin's enumeration
#: element set (``DEFAULT_BOUNDS`` carries P), so withholding the value would remove them
#: from the candidate set without saying so. The convention is declared wherever it can
#: matter (see :func:`rdbe_convention_note`) rather than left implicit.
#:
#: Metals and everything else are out. For them no convention is available, so the value
#: is withheld and :func:`rdbe` returns ``None``.
RDBE_ELEMENTS = frozenset({"C", "H", "N", "O", "S", "P", "F", "Cl", "Br", "I", "Si"})


def rdbe_unavailable_reason(formula: Formula | str) -> str | None:
    """Why :func:`rdbe` withholds a value, or ``None`` when it has one.

    The sentence names the offending elements, so a caller can pass it on instead of
    reporting an absent number with no explanation.
    """

    species = Formula.parse(formula) if isinstance(formula, str) else formula
    unsupported = sorted(symbol for symbol in species.as_dict if symbol not in RDBE_ELEMENTS)
    if not unsupported:
        return None
    return (
        "the ring-and-double-bond equivalent is only defined for C, H, N, O, S, P, Si and "
        "the halogens; this formula also contains "
        + ", ".join(unsupported)
        + ". No valence convention exists for those elements in the formula, so the value "
        "is withheld rather than guessed"
    )


def rdbe_convention_note(formula: Formula | str) -> str | None:
    """The convention a computed RDBE rests on, when the composition needs one.

    Only phosphorus needs it today. Returned as a sentence so a caller can attach it to
    the result instead of presenting a convention-dependent number as if it were not.
    """

    species = Formula.parse(formula) if isinstance(formula, str) else formula
    if "P" not in species.as_dict:
        return None
    return (
        "the ring-and-double-bond equivalent counts phosphorus as trivalent; a pentavalent "
        "phosphate (P=O drawn as a double bond) would read one higher"
    )


def rdbe(formula: Formula | str) -> float | None:
    """Ring-and-double-bond equivalent, also called double bond equivalent.

    Halogens and hydrogen count together; carbon and silicon are tetravalent and add
    one each; trivalent nitrogen and phosphorus add one to the hydrogen count:

        RDBE = (C + Si) - (H + X)/2 + (N + P)/2 + 1

    where ``X`` is the halogen count. A value of 0.5 is meaningful for a radical ion; a
    negative value has no structure.

    Returns ``None`` when the composition contains an element for which the formula is
    not defined (see :data:`RDBE_ELEMENTS` and :func:`rdbe_unavailable_reason`). ``None``
    is a **withheld answer**, not a missing one: no number has been computed, and no
    caller may treat the absence as zero.
    """

    species = Formula.parse(formula) if isinstance(formula, str) else formula
    counts = species.as_dict
    if any(symbol not in RDBE_ELEMENTS for symbol in counts):
        return None
    tetravalent = counts.get("C", 0) + counts.get("Si", 0)
    hydrogen = counts.get("H", 0)
    halogens = sum(counts.get(symbol, 0) for symbol in ("F", "Cl", "Br", "I"))
    trivalent = counts.get("N", 0) + counts.get("P", 0)
    return tetravalent - (hydrogen + halogens) / 2 + trivalent / 2 + 1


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

    The monoisotopic peak is the **most abundant** isotope of every element (IUPAC), not
    the lightest. An envelope can therefore carry **negative** keys: for iron, 54Fe is
    two neutrons below the monoisotopic 56Fe, so it is an M-2 peak. ``m_plus_1`` and
    ``m_plus_2`` are always above the monoisotopic peak, which is the direction a
    comparison with an observed M+1/M+2 is made in.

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
    """Compute the theoretical isotope envelope within ``max_shift`` neutrons.

    Each element is expanded into one option per **subset of its heavy isotopes**: the
    empty subset (all atoms at the monoisotopic, most abundant isotope) plus, for every
    isotope combination whose total neutron cost is within the window, the multinomial
    weight of choosing exactly those isotope counts among the element's atoms. The
    per-element options are then combined, and combinations are bucketed by their nominal
    mass shift.

    The window runs in **both directions** (``-max_shift`` … ``+max_shift``): an isotope
    lighter than the monoisotopic one is an M-1, M-2, … peak. For the organic elements the
    lightest isotope is the most abundant, so their envelopes are non-negative; for iron,
    selenium, zinc and about half the periodic table it is not, and the negative side is
    where 54Fe, 74Se and friends land.

    Enumerating subsets rather than "k heavy atoms of this element" is what makes
    sulfur correct. 33S costs one neutron and 34S costs two, and they are different
    isotopes: a single 34S produces an M+2 peak, which no "one heavy atom of sulfur"
    term can express. The same distinction matters for oxygen (17O and 18O) and for
    silicon.

    Args:
        formula: the composition, as a string or an already parsed :class:`Formula`.
        max_shift: how many neutrons deep to go, in either direction. The default of 4
            covers the M+4 peak a dihalogenated compound needs; raise it for a molecule
            with many chlorines or bromines.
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
        if total_shift > max_shift or total_shift < -max_shift or probability == 0.0:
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
    isotopes: how many atoms carry each one. The remaining atoms keep the **monoisotopic
    (most abundant)** isotope. Its weight is the multinomial coefficient times the
    abundance of every isotope raised to its count, and its shift is the sum of each
    isotope's neutron cost times its count.

    A heavy isotope may be **lighter** than the monoisotopic one (shift negative), which
    is why the walk evaluates the window at the leaf instead of breaking on a positive
    bound: a later negative isotope can bring the total back inside.

    Only choices within the window are kept, and at most ``max_substitutions`` atoms of an
    element may carry a heavy isotope. That second cap is a truncation, not a law of
    nature — it exists so a 113-hydrogen chain does not multiply the combination count by
    114 — and it is therefore a parameter rather than a hidden constant. It gates **which**
    choices are enumerated only; the weight of each choice is the full multinomial weight
    over all ``n`` atoms, so a choice is never down-scaled by the cap. Dropping that
    distinction is what made M+1 too small.
    """

    result: list[tuple[str, list[tuple[int, float]]]] = []
    for symbol, count in species.counts:
        isotopes = ISOTOPES[symbol]
        base_mass, base_abundance = MONOISOTOPIC_ISOTOPES[symbol]

        if len(isotopes) == 1:
            # One stable isotope: the element can only scale the M+0 peak.
            result.append((symbol, [(0, base_abundance ** count)]))
            continue

        heavy = [
            (round(mass - base_mass), abundance)
            for mass, abundance in isotopes
            if (mass, abundance) != (base_mass, base_abundance)
            and abs(round(mass - base_mass)) <= max_shift
        ]
        if not heavy:
            result.append((symbol, [(0, base_abundance ** count)]))
            continue

        substitution_cap = min(count, max_substitutions)
        element_options: list[tuple[int, float]] = []

        def walk(index: int, used: int, shift: int, weight: float) -> None:
            if index == len(heavy):
                if shift > max_shift or shift < -max_shift:
                    return
                remaining = count - used
                element_options.append(
                    (shift, weight * base_abundance ** remaining)
                )
                return
            isotope_shift, isotope_abundance = heavy[index]
            for taken in range(0, substitution_cap - used + 1):
                walk(
                    index + 1,
                    used + taken,
                    shift + isotope_shift * taken,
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
    rdbe: float | None
    isotope: IsotopePattern
    #: Per adduct hypothesis: the mass error in ppm implied for that hypothesis.
    mass_error_ppm_by_adduct: dict[str, float]

    def as_dict(self) -> dict[str, object]:
        """The enumerated formula as a plain dict.

        ``isotope_theory`` is expressed the way the state expresses it — relative to the
        monoisotopic peak — so the same key name cannot mean two different things
        depending on who serialised it. :meth:`IsotopePattern.as_dict` is the absolute
        form and is not comparable against ``isotope_observed``.

        ``rdbe`` is absent when it was withheld, not ``null``: a key with no value is
        what the state convention forbids, and a reader would otherwise have to guess
        whether the number is missing or was never computed.
        """

        value: dict[str, object] = {
            "formula": self.formula,
            "neutral_mass": rounded(self.neutral_mass, _MASS_DIGITS),
            "isotope_theory": self.isotope.as_observed_ratios(),
            "mass_error_ppm_by_adduct": {
                label: rounded(value, 2)
                for label, value in self.mass_error_ppm_by_adduct.items()
            },
        }
        if self.rdbe is not None:
            value["rdbe"] = rounded(self.rdbe, 2)
        return value


def enumerate_formulas(
    neutral_mass: float,
    tolerance_ppm: float,
    *,
    bounds: Mapping[str, tuple[int, int]] | None = None,
    elements: Sequence[str] | None = None,
    require_integer_rdbe: bool = False,
    keep_undefined_rdbe: bool = False,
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
            number, which is true of closed-shell neutrals. A composition whose RDBE was
            withheld (see :data:`RDBE_ELEMENTS`) cannot be shown to be closed-shell, so
            it is dropped too — and counted in ``dropped_by_undefined_rdbe`` rather than
            disappearing.
        keep_undefined_rdbe: keep compositions whose RDBE was withheld. The default is
            ``False`` because the RDBE window is a plausibility filter, and a composition
            that cannot be tested against it has not passed it; keeping them by default
            would flood a 5 ppm window with metal-containing salts (measured: 19 kept
            becomes 73 on a 195 Da target, nearly all of them sodium or phosphorus salts).
            A caller that wants the wider set says so, and the count of what the filter
            removed stays in ``dropped_by_undefined_rdbe`` either way.
        rdbe_min, rdbe_max: the accepted RDBE window. It does not apply to a composition
            whose RDBE was withheld: there is no value to compare, and dropping it on a
            comparison that never happened would be a silent removal.
        max_combinations: refuse rather than run for a very long time.
        stats: optional mapping filled in with the counters of this walk:
            ``combinations_visited``, ``max_combinations``, ``compositions_in_window``
            (before any chemistry filter), ``dropped_by_rdbe_window``,
            ``dropped_by_integer_rdbe``, ``dropped_by_undefined_rdbe``,
            ``rdbe_not_computed`` (kept with an absent RDBE), ``kept``, ``rdbe_window``
            and ``element_order``. Diagnostic only: nothing reads it back, and it is left
            untouched when the walk raises.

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
            key=lambda symbol: -MONOISOTOPIC_MASS[symbol],
        )
    )
    for symbol in order:
        if symbol not in limits:
            raise ValueError(f"element '{symbol}' has no bounds")
        if not has_isotope_data(symbol):
            raise ValueError(f"element '{symbol}' has no isotope data")

    window = neutral_mass * tolerance_ppm * 1e-6
    low_mass = neutral_mass - window
    high_mass = neutral_mass + window
    #: The pruning ceiling, computed once: the walk adds a node per comparison, so the margin is
    #: folded in here rather than added on every visit.
    high_limit = high_mass + PRUNE_SLACK

    #: Monoisotopic mass per element, used for the mass-budget pruning.
    monoisotopic = {symbol: MONOISOTOPIC_MASS[symbol] for symbol in order}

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
    dropped_undefined = 0
    undefined_rdbe = 0
    kept = 0

    def walk(index: int, mass: float) -> None:
        nonlocal visited, in_window, dropped_rdbe, dropped_integer, dropped_undefined
        nonlocal undefined_rdbe, kept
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
            if value is None:
                if require_integer_rdbe or not keep_undefined_rdbe:
                    dropped_undefined += 1
                    return
                undefined_rdbe += 1
            else:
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
                "dropped_by_undefined_rdbe": dropped_undefined,
                "rdbe_not_computed": undefined_rdbe,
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
    keep_undefined_rdbe: bool = False,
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
        keep_undefined_rdbe: keep compositions whose RDBE was withheld (see
            :func:`enumerate_formulas`). The default drops them and counts them.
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
            keep_undefined_rdbe=keep_undefined_rdbe,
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
                "dropped_by_undefined_rdbe",
                "rdbe_not_computed",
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
