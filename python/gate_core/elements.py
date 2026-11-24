"""The element data every number in this plugin is computed from.

The periodic table is **RDKit's**, read at first use and cached; it is not a hand-written
table. That is deliberate: a hand-maintained table has to be extended by hand, and every
extension is a chance to introduce a wrong mass that then feeds the judgement layer.
RDKit supplies the isotope masses, the natural abundances and the conventional atomic
weights for every element, and the same numbers a chemistry reference gives.

The tables are built **lazily**, so importing this module (and therefore starting the
worker) does not require RDKit. The first calculation that needs the table raises
:class:`ChemistryUnavailable` if it cannot be imported, which the tool layer reports as
"the toolkit is missing" rather than as a mysterious crash.

Definitions, because they are easy to get wrong:

* ``ISOTOPES`` is ordered by **mass**, lightest first, so it reads like a spectrum. That
  order is not what the monoisotopic peak is chosen by.
* The **monoisotopic isotope is the most abundant one** (IUPAC), selected by abundance —
  not entry 0. For iron, 54Fe (5.8 %) is lighter and 56Fe (91.8 %) is monoisotopic.
* An isotope envelope therefore allows **negative** shifts: an isotope lighter than the
  monoisotopic one is an M-1, M-2, … peak.
* ``ATOMIC_WEIGHTS`` are the conventional atomic weights, which are not a weighted mean
  over the isotope abundances here (aspirin: 180.159 versus 180.157769).
* Elements with no naturally occurring isotope (technetium and everything past it in the
  table) have **no** entry in ``ISOTOPES`` and no monoisotopic mass. A formula naming one
  is refused by name, as "no isotope data", not as a syntax error.
"""

from __future__ import annotations

#: Identifies the element data a result was produced with.
TABLE_VERSION = "rdkit-periodic-table/1"

#: Every element symbol the IUPAC periodic table defines, in atomic-number order.
#:
#: Kept static rather than read from RDKit so the "not an element at all" refusal works
#: without the toolkit: ``Xx`` is rejected as a typo before anything is imported, while
#: ``Tc`` (a real element with no natural isotope) is rejected by name after the table
#: is read.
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

#: Highest isotope mass number probed when reading an element's isotopes.
#:
#: The heaviest naturally occurring nuclide is well below this; indices past the last
#: real isotope answer with a zero mass, which is how the probe stops.
MAX_ISOTOPE_MASS_NUMBER = 300

#: Below this natural abundance an isotope is not treated as naturally occurring. RDKit
#: reports a zero abundance for elements with no stable isotope (technetium, promethium,
#: and everything past uranium in practice), and those must not produce a monoisotopic
#: mass.
MIN_NATURAL_ABUNDANCE = 1e-9


class ChemistryUnavailable(RuntimeError):
    """The chemistry toolkit is not importable in this interpreter.

    A distinct type so the tool layer can say "RDKit is missing" instead of reporting an
    internal crash, and so a caller can tell "this machine cannot compute masses" from
    "this formula is wrong".
    """


def _toolkit():
    """Import and return ``rdkit.Chem``, or raise :class:`ChemistryUnavailable`."""

    try:
        from rdkit import Chem
    except Exception as error:  # noqa: BLE001 - any import failure means the same thing
        raise ChemistryUnavailable(
            "dsh-verdict computes masses and isotope patterns with RDKit, which is not "
            "importable in this interpreter. Install it with "
            "`pip install -r requirements.txt` (rdkit is listed there). "
            f"The import failed with: {error}"
        ) from error
    return Chem


def toolkit_available() -> bool:
    """Report whether the chemistry toolkit can be imported, without raising."""

    try:
        _toolkit()
    except ChemistryUnavailable:
        return False
    return True


def toolkit_version() -> str:
    """The toolkit version a result was produced with, e.g. ``2026.03.6``."""

    _toolkit()
    import rdkit

    return str(rdkit.__version__)


def select_monoisotopic(isotopes: tuple[tuple[float, float], ...]) -> tuple[float, float]:
    """The monoisotopic isotope of one element: the **most abundant** one.

    This is the IUPAC definition. It is deliberately not "the first entry": the table is
    sorted by mass so the envelope reads left to right, and for an element whose lightest
    isotope is a minority species those two rules give different answers.
    """

    return max(isotopes, key=lambda isotope: isotope[1])


class _LazyTable(dict):
    """A dict whose contents are built on first use.

    Subclassing ``dict`` rather than wrapping a mapping keeps every existing call site
    (``ISOTOPES[symbol]``, ``.items()``, ``len()``) working unchanged, while deferring
    the RDKit import until a number is actually needed. Mutating the table marks it
    loaded, so a test that substitutes a fake element does not get overwritten by the
    real table on the next read.
    """

    def __init__(self, factory):
        super().__init__()
        self._factory = factory
        self._loaded = False

    def _load(self) -> None:
        if not self._loaded:
            super().update(self._factory())
            self._loaded = True

    def __getitem__(self, key):
        self._load()
        return super().__getitem__(key)

    def __iter__(self):
        self._load()
        return super().__iter__()

    def __len__(self):
        self._load()
        return super().__len__()

    def __contains__(self, key):
        self._load()
        return super().__contains__(key)

    def __repr__(self):
        self._load()
        return super().__repr__()

    def get(self, key, default=None):
        self._load()
        return super().get(key, default)

    def items(self):
        self._load()
        return super().items()

    def keys(self):
        self._load()
        return super().keys()

    def values(self):
        self._load()
        return super().values()

    def copy(self):
        self._load()
        return super().copy()

    def update(self, *args, **kwargs):
        self._loaded = True
        super().update(*args, **kwargs)

    def __setitem__(self, key, value):
        self._loaded = True
        super().__setitem__(key, value)

    def __delitem__(self, key):
        self._loaded = True
        super().__delitem__(key)

    def clear(self):
        self._loaded = True
        super().clear()


def _build_isotopes() -> dict[str, tuple[tuple[float, float], ...]]:
    """Read every element's naturally occurring isotopes from the toolkit.

    The result is ``symbol -> ((mass, abundance_fraction), …)`` ordered by mass. An
    element with no naturally occurring isotope is left out of the table entirely, which
    is what makes the "no isotope data" refusal at parse time possible.
    """

    Chem = _toolkit()
    table = Chem.GetPeriodicTable()
    result: dict[str, tuple[tuple[float, float], ...]] = {}
    for atomic_number in range(1, len(KNOWN_ELEMENTS) + 1):
        symbol = table.GetElementSymbol(atomic_number)
        entries: list[tuple[float, float]] = []
        for mass_number in range(1, MAX_ISOTOPE_MASS_NUMBER + 1):
            mass = table.GetMassForIsotope(atomic_number, mass_number)
            if mass <= 0.0:
                continue
            abundance = table.GetAbundanceForIsotope(atomic_number, mass_number) / 100.0
            if abundance <= MIN_NATURAL_ABUNDANCE:
                continue
            entries.append((float(mass), float(abundance)))
        if entries:
            entries.sort()
            result[symbol] = tuple(entries)
    return result


def _build_monoisotopic_isotopes() -> dict[str, tuple[float, float]]:
    return {symbol: select_monoisotopic(entries) for symbol, entries in ISOTOPES.items()}


def _build_monoisotopic_mass() -> dict[str, float]:
    return {symbol: isotope[0] for symbol, isotope in MONOISOTOPIC_ISOTOPES.items()}


def _build_atomic_weights() -> dict[str, float]:
    Chem = _toolkit()
    table = Chem.GetPeriodicTable()
    return {
        table.GetElementSymbol(atomic_number): float(table.GetAtomicWeight(atomic_number))
        for atomic_number in range(1, len(KNOWN_ELEMENTS) + 1)
    }


#: Monoisotopic mass and representative natural abundance of every stable isotope the
#: toolkit knows: ``symbol -> ((mass, abundance_fraction), …)``, ordered by mass.
ISOTOPES: dict[str, tuple[tuple[float, float], ...]] = _LazyTable(_build_isotopes)

#: Per element, the isotope the monoisotopic mass and the envelope's M+0 are based on.
MONOISOTOPIC_ISOTOPES: dict[str, tuple[float, float]] = _LazyTable(
    _build_monoisotopic_isotopes
)

#: Per element, the mass of :data:`MONOISOTOPIC_ISOTOPES`. Its own table because the
#: enumeration's mass budget asks for it once per visited node.
MONOISOTOPIC_MASS: dict[str, float] = _LazyTable(_build_monoisotopic_mass)

#: Conventional atomic weights, for the average mass.
ATOMIC_WEIGHTS: dict[str, float] = _LazyTable(_build_atomic_weights)


def is_element(symbol: str) -> bool:
    """Report whether ``symbol`` is an element symbol at all."""

    return symbol in _KNOWN


def has_isotope_data(symbol: str) -> bool:
    """Report whether the toolkit has naturally occurring isotopes for this element."""

    return symbol in ISOTOPES


def has_atomic_weight(symbol: str) -> bool:
    """Report whether the toolkit has a conventional atomic weight for this element."""

    return symbol in ATOMIC_WEIGHTS
