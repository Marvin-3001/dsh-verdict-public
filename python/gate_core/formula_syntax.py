"""Reading a written formula into a composition, without guessing.

A written formula is a claim about composition. This module is the only place that claim
is turned into counts, and it is deliberately strict: an input it cannot read exactly is
refused, because a formula that parses "approximately" is worse than one that does not
parse at all — the caller would go on to quote a mass that belongs to nothing.

The grammar accepts what a chemistry reference writes: element symbols with counts,
nested groups with a multiplier, dot-separated components, and a charge. It refuses
isotope labels, radicals and a leading stoichiometric multiplier **by name**, so the
caller is told which of them it wrote rather than that the input was "invalid".

**One ambiguity is reported, not silently resolved.** ``C13H26NO2+`` is read the way the
written convention reads it — the trailing ``2`` is a charge magnitude, so ``O2`` is one
oxygen and the ion is doubly charged. That is a defensible reading and it is what
``[SO4]2-`` needs, but for an input that probably meant "one O2, charge +1" the answer is
wrong by an entire oxygen. The parse therefore carries a :class:`ParseNote` saying what
was read; the caller decides whether to surface it as a warning. It is not made an error
because the same convention is correct for the bracketed forms.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Mapping

from .elements import MONOISOTOPIC_MASS, has_isotope_data, is_element

#: Above this many atoms of one element the number is far past any real molecule and is
#: more likely a typo than an intention.
MAX_ATOM_COUNT = 100_000

#: Above this total atom count a single formula is not a molecule, whatever it is.
MAX_TOTAL_ATOMS = 200_000

#: A charge outside this range is refused as a typo rather than reported as a physically
#: implausible ion. It is the same ceiling the bracketed forms need (``[SO4]2-``).
MAX_ABS_CHARGE = 20

#: Codes of the non-fatal observations :meth:`Formula.parse` can record.
CHARGE_TAKEN_FROM_COUNT_DIGITS = "CHARGE_TAKEN_FROM_COUNT_DIGITS"

_SEPARATORS = frozenset({".", "\u00b7", "*"})
_OPENING = {"(": ")", "[": "]", "{": "}"}
_SYMBOL_RE = re.compile(r"[A-Z][a-z]?")
_COUNT_RE = re.compile(r"\d+")
_CHARGE_RE = re.compile(r"\^(?:(\d*)([+-])|([+-])(\d+))|(\d*)([+-])")
_STRIP_RE = re.compile(r"[\s,;]+")


class FormulaSyntaxError(ValueError):
    """The input is not a formula this module can read.

    A ``ValueError`` subclass so every existing ``except ValueError`` in the plugin keeps
    working, with a machine-readable :attr:`code` for the caller that wants to say more
    than the message does.
    """

    def __init__(self, message: str, *, code: str = "INVALID_FORMULA", position: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.position = position


@dataclass(frozen=True)
class ParseNote:
    """A non-fatal observation about a formula that did parse.

    ``code`` is what a caller keys on; ``message`` is the sentence for a human, and it
    says what was read and what it cost.
    """

    code: str
    message: str
    detail: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class Component:
    """One dot-separated part of a formula, with its own charge."""

    label: str
    counts: tuple[tuple[str, int], ...]
    charge: int = 0

    @property
    def as_dict(self) -> dict[str, int]:
        return dict(self.counts)

    def __str__(self) -> str:
        return hill_formula(self.as_dict) + charge_suffix(self.charge)


def charge_suffix(charge: int) -> str:
    """Render a net charge the way a formula writes it: empty, ``+``, ``2-``, …"""

    if charge == 0:
        return ""
    sign = "+" if charge > 0 else "-"
    magnitude = abs(charge)
    return sign if magnitude == 1 else f"{magnitude}{sign}"


def hill_formula(counts: Mapping[str, int]) -> str:
    """Render a composition in Hill notation.

    Carbon first, then hydrogen, then every other element alphabetically — and with no
    carbon, every element alphabetically. This is computed here rather than taken from a
    toolkit, whose ordering follows the convention for organic compositions but not for
    inorganic ones.
    """

    order = sorted(counts)
    if "C" in counts:
        order = ["C"] + (["H"] if "H" in counts else []) + [s for s in order if s not in ("C", "H")]
    return "".join(
        symbol if counts[symbol] == 1 else f"{symbol}{counts[symbol]}"
        for symbol in order
    )


@dataclass(frozen=True)
class Formula:
    """An elemental composition, optionally with components and a net charge.

    ``counts`` is always the **totals** of every component, so every existing consumer
    (mass, RDBE, isotope pattern, Hill rendering) keeps working on a multi-component
    formula without knowing it had components. ``components`` records how the input was
    written, which is what makes a salt or a hydrate distinguishable from its summed
    composition; it is empty for a formula built directly from counts.
    """

    counts: tuple[tuple[str, int], ...]
    components: tuple[Component, ...] = ()
    charge: int = 0

    @classmethod
    def parse(cls, text: str, *, notes: list[ParseNote] | None = None) -> "Formula":
        """Parse a formula string such as ``C5H2Cl3N``, ``Ca(OH)2`` or ``C2H6O.H2O``.

        Args:
            text: the formula as written.
            notes: optional sink that receives the non-fatal observations, in the order
                they were found. A caller that ignores them loses only the explanation,
                never the parse.

        Raises:
            FormulaSyntaxError: naming what is wrong — an unknown element, an element
                this table has no isotope data for, a count that is zero or too large,
                an unbalanced bracket, an isotope label, a leading multiplier, or an
                implausible charge.
        """

        if not isinstance(text, str):
            raise FormulaSyntaxError(
                f"a formula must be a string, got {type(text).__name__}", code="NOT_A_STRING"
            )
        stripped = text.strip()
        if not stripped:
            raise FormulaSyntaxError("an empty formula cannot be parsed", code="EMPTY_FORMULA")
        if _looks_like_isotope_label(stripped):
            raise FormulaSyntaxError(
                "this input labels specific isotopes, which a composition cannot express: an "
                "isotope label changes the mass without changing the element counts. Give the "
                "elemental formula instead.",
                code="ISOTOPE_LABEL_UNSUPPORTED",
            )
        if _looks_like_multiplier(stripped):
            raise FormulaSyntaxError(
                "this input starts with a stoichiometric multiplier, which a composition cannot "
                "express. Give the composition of one formula unit instead.",
                code="MULTIPLIER_UNSUPPORTED",
            )

        normalized = _STRIP_RE.sub("", stripped)
        if not normalized:
            raise FormulaSyntaxError("an empty formula cannot be parsed", code="EMPTY_FORMULA")

        parser = _Parser(normalized)
        components = parser.parse()
        if notes is not None:
            notes.extend(parser.notes)

        totals: dict[str, int] = {}
        for component in components:
            for symbol, number in component.counts:
                totals[symbol] = totals.get(symbol, 0) + number
        if sum(totals.values()) > MAX_TOTAL_ATOMS:
            raise FormulaSyntaxError(
                f"the formula describes {sum(totals.values())} atoms, above the limit of "
                f"{MAX_TOTAL_ATOMS}",
                code="IMPLAUSIBLE_TOTAL",
            )
        charge = sum(component.charge for component in components)
        return cls(tuple(sorted(totals.items())), tuple(components), charge)

    @property
    def as_dict(self) -> dict[str, int]:
        return dict(self.counts)

    def __str__(self) -> str:
        """Hill notation of the totals, with the charge in a bracketed form.

        A multi-component formula renders as its summed composition here; the components
        are on :attr:`components` for the caller that wants to say "this is a hydrate".
        The totals are what the mass and the isotope pattern are computed from, so this
        is the right canonical string for a state or a report.

        A charged formula is bracketed — ``[C13H26NO]2+``, not ``C13H26NO2+`` — because
        the unbracketed form cannot be told apart from a singly charged C13H26NO2, and a
        canonical string whose meaning depends on where the eye stops is not canonical.
        """

        rendered = hill_formula(self.as_dict)
        return rendered if self.charge == 0 else f"[{rendered}]{charge_suffix(self.charge)}"


def _looks_like_isotope_label(text: str) -> bool:
    return re.search(r"\[\d+[A-Z][a-z]?\]", text) is not None or re.match(r"^(D|T)(\d|$)", text) is not None


def _looks_like_multiplier(text: str) -> bool:
    return re.match(r"^\d+\s*[A-Za-z(\[]", text) is not None


class _Parser:
    """A recursive-descent reader for the accepted grammar.

    Accepts, with ``n`` and ``m`` integers and ``E`` an element symbol::

        formula    := component ('.' | '·' | '*') component
        component  := sequence [charge] | '[' sequence ']' [digits] [charge]
        sequence   := term+
        term       := E [digits] | '(' sequence ')' [digits] | '[' sequence ']' [digits]
        charge     := ['^'] [digits] ('+' | '-') | '^' ('+' | '-') digits
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.position = 0
        self.notes: list[ParseNote] = []
        #: ``(digits, magnitude, start)`` of the charge last read, for the ambiguity note.
        self._last_charge: tuple[str, int, int] | None = None
        #: The element symbol read most recently, so the ambiguity note can name the
        #: element whose count the charge consumed.
        self._last_symbol: str | None = None

    # -- lexing ------------------------------------------------------------

    def at_end(self) -> bool:
        return self.position >= len(self.text)

    def peek(self) -> str:
        return self.text[self.position] if self.position < len(self.text) else ""

    def _error(self, code: str, message: str) -> FormulaSyntaxError:
        return FormulaSyntaxError(message, code=code, position=self.position)

    def take_symbol(self) -> str | None:
        """Read one element symbol, or raise when the token cannot be an element.

        A symbol-like token that is a real element without isotope data (``Fe``) is
        refused by name; one that is not an element at all (``Xx``) is refused as
        unknown. The two have different fixes, so they are not collapsed into one
        "invalid syntax".
        """

        match = _SYMBOL_RE.match(self.text, self.position)
        if match is None:
            return None
        candidate = match.group(0)
        if has_isotope_data(candidate):
            self.position = match.end()
            return candidate
        if is_element(candidate):
            raise self._error(
                "ELEMENT_WITHOUT_ISOTOPE_DATA",
                f"'{self.text}' contains the element '{candidate}', for which this table has no "
                "isotope data, so no mass, RDBE or isotope pattern can be computed for it",
            )
        single = candidate[0]
        if has_isotope_data(single):
            self.position += 1
            return single
        if is_element(single):
            raise self._error(
                "ELEMENT_WITHOUT_ISOTOPE_DATA",
                f"'{self.text}' contains the element '{single}', for which this table has no "
                "isotope data, so no mass, RDBE or isotope pattern can be computed for it",
            )
        raise self._error(
            "UNKNOWN_ELEMENT",
            f"'{self.text}' contains an unknown element symbol '{candidate}'",
        )

    def take_count(self) -> int | None:
        """Read the count after an element or a group.

        A digit run immediately followed by a sign is a charge, not a count: that is what
        keeps ``[SO4]2-`` one sulfate group rather than two. The charge itself is read
        later, and the ambiguity it creates elsewhere is reported in :meth:`parse`.
        """

        match = _COUNT_RE.match(self.text, self.position)
        if match is None:
            return None
        after = match.end()
        if after < len(self.text) and self.text[after] in "+-":
            return None
        self.position = after
        number = int(match.group(0))
        if number == 0:
            raise self._error("ZERO_COUNT", f"'{self.text}' gives an element or group a count of zero")
        if number > MAX_ATOM_COUNT:
            raise self._error(
                "IMPLAUSIBLE_COUNT",
                f"'{self.text}' gives an element or group a count of {number}, above the limit "
                f"of {MAX_ATOM_COUNT}",
            )
        return number

    def take_charge(self) -> int | None:
        """Read a charge suffix such as ``2-``, ``+``, ``^2-`` or ``^-3``."""

        match = _CHARGE_RE.match(self.text, self.position)
        if match is None:
            self._last_charge = None
            return None
        start = self.position
        if match.group(2) is not None:  # ^n+ / ^n-
            digits = match.group(1) or ""
            magnitude = int(digits) if digits else 1
            sign = 1 if match.group(2) == "+" else -1
        elif match.group(3) is not None:  # ^+n / ^-n
            digits = match.group(4)
            magnitude = int(digits)
            sign = 1 if match.group(3) == "+" else -1
        else:  # n+ / n- / + / -
            digits = match.group(5) or ""
            magnitude = int(digits) if digits else 1
            sign = 1 if match.group(6) == "+" else -1
        self.position = match.end()
        if magnitude > MAX_ABS_CHARGE:
            raise FormulaSyntaxError(
                f"'{self.text}' carries the charge {sign * magnitude:+d}, beyond the limit of "
                f"{MAX_ABS_CHARGE}",
                code="IMPLAUSIBLE_CHARGE",
                position=start,
            )
        self._last_charge = (digits, magnitude, start)
        return sign * magnitude

    # -- grammar -----------------------------------------------------------

    def parse_sequence(self, closing: str | None) -> dict[str, int]:
        counts: dict[str, int] = {}
        saw_term = False
        while not self.at_end():
            character = self.peek()
            if closing is not None and character == closing:
                break
            if character in _SEPARATORS:
                break
            if character in ")]}" and closing is None:
                raise self._error(
                    "UNBALANCED_BRACKET",
                    f"'{self.text}' has a closing bracket {character!r} at position "
                    f"{self.position} with no opening bracket",
                )
            if character in _OPENING:
                group = self.parse_group()
                for symbol, number in group.items():
                    counts[symbol] = counts.get(symbol, 0) + number
                saw_term = True
                continue
            if character.isdigit() or character in "+-^":
                if closing is None:
                    # A charge ends the component; leave it for parse_component.
                    start = self.position
                    if self.take_charge() is not None:
                        self.position = start
                        break
                    self.position = start
                raise self._error(
                    "COUNT_WITHOUT_ELEMENT",
                    f"'{self.text}' has {character!r} at position {self.position} that does not "
                    "follow an element or a bracket group",
                )
            symbol = self.take_symbol()
            if symbol is None:
                raise self._error(
                    "INVALID_SYNTAX",
                    f"'{self.text}' has {self.text[self.position]!r} at position "
                    f"{self.position}, which is not an element symbol, a bracket, a count, or "
                    "a component separator",
                )
            number = self.take_count()
            self._last_symbol = symbol
            counts[symbol] = counts.get(symbol, 0) + (1 if number is None else number)
            saw_term = True
        if not saw_term:
            raise self._error(
                "EMPTY_GROUP",
                f"'{self.text}' has no element at position {self.position}",
            )
        return counts

    def parse_group(self) -> dict[str, int]:
        opening = self.peek()
        closing = _OPENING[opening]
        start = self.position
        self.position += 1
        inner = self.parse_sequence(closing)
        if self.peek() != closing:
            raise self._error(
                "UNBALANCED_BRACKET",
                f"'{self.text}' opens {opening!r} at position {start} and never closes it",
            )
        self.position += 1
        multiplier = self.take_count()
        factor = 1 if multiplier is None else multiplier
        return {symbol: number * factor for symbol, number in inner.items()}

    def _note_ambiguous_charge(self) -> None:
        """Report a charge read from a bare digit run that follows an element symbol.

        ``C13H26NO2+`` is read as a doubly charged C13H26NO — the convention that makes
        ``[SO4]2-`` work. It is also very likely a typo for a singly charged C13H26NO2, and
        the two differ by an oxygen. The parse stays as it is; the note says what was read
        and what it cost, because only the caller knows which reading was meant.
        """

        if self._last_charge is None:
            return
        digits, magnitude, start = self._last_charge
        if not digits or magnitude <= 1:
            return
        if start == 0 or not self.text[start - 1].isalpha():
            return
        element = self._last_symbol or self.text[start - 1]
        atom_mass = MONOISOTOPIC_MASS[element] if has_isotope_data(element) else 0.0
        lost = (magnitude - 1) * atom_mass
        written = self.text[: start + len(digits)]
        self.notes.append(
            ParseNote(
                CHARGE_TAKEN_FROM_COUNT_DIGITS,
                f"the trailing {digits!r} was read as a charge of {magnitude:+d}, so "
                f"'{element}{digits}' is counted as one '{element}' (about {lost:.4f} Da "
                f"lighter than the '{element}{digits}' it looks like). Write "
                f"'{written}^+' (or '[...]+' around the whole ion) if a singly charged ion "
                "was meant.",
                detail={"charge": magnitude, "digit": digits, "element": element},
            )
        )

    def parse_component(self, index: int) -> Component:
        start = self.position
        if self.peek() == "[":
            self.position += 1
            counts = self.parse_sequence("]")
            if self.peek() != "]":
                raise self._error(
                    "UNBALANCED_BRACKET",
                    f"'{self.text}' opens '[' at position {start} and never closes it",
                )
            self.position += 1
            multiplier = self.take_count()
            if multiplier is not None:
                counts = {symbol: number * multiplier for symbol, number in counts.items()}
        else:
            counts = self.parse_sequence(None)
        charge = self.take_charge()
        self._note_ambiguous_charge()
        return Component(
            label=f"component {index + 1}",
            counts=tuple(sorted(counts.items())),
            charge=0 if charge is None else charge,
        )

    def parse(self) -> list[Component]:
        components: list[Component] = []
        while not self.at_end():
            while not self.at_end() and self.peek() in _SEPARATORS:
                self.position += 1
                if self.at_end():
                    raise self._error(
                        "INVALID_SYNTAX",
                        f"'{self.text}' ends with a component separator",
                    )
            components.append(self.parse_component(len(components)))
            if self.at_end():
                break
            if self.peek() not in _SEPARATORS:
                raise self._error(
                    "INVALID_SYNTAX",
                    f"'{self.text}' has {self.text[self.position]!r} at position "
                    f"{self.position}, which is not a component separator",
                )
        if not components:
            raise self._error("EMPTY_FORMULA", "an empty formula cannot be parsed")
        return components
