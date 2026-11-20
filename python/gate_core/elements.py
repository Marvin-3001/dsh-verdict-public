"""The element data every number in this plugin is computed from.

Two tables, and they answer different questions:

``ISOTOPES``
    Mass and natural abundance of every stable isotope of the elements this plugin can
    reason about. The tuple is ordered by **mass**, lightest first, and that order is
    load-bearing: :func:`gate_core.chemistry.isotope_pattern` treats entry 0 as the
    monoisotopic peak and the rest as heavy-isotope substitutions.
    For all twelve elements here the lightest isotope is also the most abundant, so the
    two possible readings of "monoisotopic" coincide. That is a property of this table,
    not of chemistry in general, and it is why the table does not grow casually: add
    iron and the lightest isotope (54Fe, 5.8 %) is no longer the most abundant one
    (56Fe, 91.8 %), and every mass computed from it would be about 2 Da light. Until the
    isotope envelope is generalised to put the most probable isotopologue at M+0, the
    table stays at the elements where the two definitions agree.

``ATOMIC_WEIGHTS``
    Conventional atomic weights, for the average mass. These are **not** derived from
    ``ISOTOPES``: a weighted mean over the isotope abundances here gives a different
    number from the CIAAW conventional weight (aspirin: 180.157769 versus 180.159), and
    the plugin reports the conventional one because that is the number a chemistry
    reference gives for the same formula.

``KNOWN_ELEMENTS``
    Every element symbol, including those this table has no isotope data for. It exists
    so a refusal can say which of two things went wrong: the input is not an element at
    all, or it is one whose mass this table cannot supply. Those have different fixes.
"""

from __future__ import annotations

#: Identifies the element data a result was produced with.
TABLE_VERSION = "gate-elements/1"

#: Monoisotopic mass and representative natural abundance of every stable isotope this
#: plugin knows. A tuple is ``(mass, natural abundance)``.
#:
#: Ordered by mass, lightest first. Abundances are IUPAC/CIAAW representative isotopic
#: abundances, as used for theoretical isotope patterns in mass spectrometry.
#:
#: **Intensities are relative to the monoisotopic peak, which is itself below 100 %.**
#: That is the standard definition and it matters: for a molecule with several chlorine
#: atoms the monoisotopic peak is a minority species, so ``M+1 / M`` is far below the
#: familiar "one 13C per carbon" rule of thumb. CH2Cl2, checked as a unit test, gives
#: M+1 = 1.1 % and M+2 = 10.8 % of M — not 6.4 % and 63 %.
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

#: Conventional atomic weights (IUPAC/CIAAW), in the precision this table carries.
#:
#: Three decimal places for most elements is not enough to reproduce an exact mass —
#: that is what :data:`ISOTOPES` is for — and it is enough for the average mass, which
#: is a quantity of three or four significant figures by nature.
ATOMIC_WEIGHTS: dict[str, float] = {
    "H": 1.008,
    "C": 12.011,
    "N": 14.007,
    "O": 15.999,
    "P": 30.974,
    "S": 32.067,
    "F": 18.998,
    "Cl": 35.453,
    "Br": 79.904,
    "I": 126.904,
    "Si": 28.086,
    "Na": 22.99,
}

#: Every element symbol the IUPAC periodic table defines, in atomic-number order.
#:
#: Kept so a formula naming an element outside :data:`ISOTOPES` is refused by name
#: ("this table has no isotope data for Fe") rather than as a syntax error ("not an
#: element"). The two answers have different fixes, and collapsing them would send a
#: reader looking for a typo that is not there.
KNOWN_ELEMENTS: tuple[str, ...] = (
    "H", "He", "Li", "Be", "B", "C", "N", "O", "F", "Ne",
    "Na", "Mg", "Al", "Si", "P", "S", "Cl", "Ar", "K", "Ca",
    "Sc", "Ti", "V", "Cr", "Mn", "Fe", "Co", "Ni", "Cu", "Zn",
    "Ga", "Ge", "As", "Se", "Br", "Kr", "Rb", "Sr", "Y", "Zr",
    "Nb", "Mo", "Tc", "Ru", "Rh", "Pd", "Ag", "Cd", "In", "Sn",
    "Sb", "Te", "I", "Xe", "Cs", "Ba", "La", "Ce", "Pr", "Nd",
    "Pm", "Sm", "Eu", "Gd", "Tb", "Dy", "Ho", "Er", "Tm", "Yb",
    "Lu", "Hf", "Ta", "W", "Re", "Os", "Ir", "Pt", "Au", "Hg",
    "Tl", "Pb", "Bi", "Po", "At", "Rn", "Fr", "Ra", "Ac", "Th",
    "Pa", "U", "Np", "Pu", "Am", "Cm", "Bk", "Cf", "Es", "Fm",
    "Md", "No", "Lr", "Rf", "Db", "Sg", "Bh", "Hs", "Mt", "Ds",
    "Rg", "Cn", "Nh", "Fl", "Mc", "Lv", "Ts", "Og",
)

_KNOWN = frozenset(KNOWN_ELEMENTS)


def is_element(symbol: str) -> bool:
    """Report whether ``symbol`` is an element symbol at all."""

    return symbol in _KNOWN


def has_isotope_data(symbol: str) -> bool:
    """Report whether :data:`ISOTOPES` carries this element."""

    return symbol in ISOTOPES


def has_atomic_weight(symbol: str) -> bool:
    """Report whether :data:`ATOMIC_WEIGHTS` carries this element."""

    return symbol in ATOMIC_WEIGHTS
