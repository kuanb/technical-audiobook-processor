from __future__ import annotations

import xml.etree.ElementTree as ET

from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException

GREEK = {
    "α": "alpha",
    "β": "beta",
    "γ": "gamma",
    "δ": "delta",
    "Δ": "capital delta",
    "ε": "epsilon",
    "ϵ": "epsilon",
    "η": "eta",
    "θ": "theta",
    "λ": "lambda",
    "μ": "mu",
    "π": "pi",
    "ρ": "rho",
    "σ": "sigma",
    "τ": "tau",
    "φ": "phi",
    "ω": "omega",
}
OPERATORS = {
    "+": "plus",
    "-": "minus",
    "−": "minus",
    "±": "plus or minus",
    "×": "times",
    "·": "times",
    "\u2062": "times",
    "÷": "divided by",
    "/": "divided by",
    "=": "equals",
    "≈": "approximately equals",
    "≠": "does not equal",
    "<": "is less than",
    ">": "is greater than",
    "≤": "is less than or equal to",
    "≥": "is greater than or equal to",
    "⩽": "is less than or equal to",
    "⩾": "is greater than or equal to",
    "∈": "belongs to",
    "∉": "does not belong to",
    "∀": "for every",
    "∑": "sum",
    "∏": "product",
    "max": "maximum",
    "min": "minimum",
    "∞": "infinity",
    "%": "percent",
    "(": "open parenthesis",
    ")": "close parenthesis",
    "[": "open bracket",
    "]": "close bracket",
    "{": "open brace",
    "}": "close brace",
    ",": "comma",
    ";": "semicolon",
    ":": "colon",
    "…": "and so on",
    "|": "vertical bar",
    "∣": "vertical bar",
    "\u2061": "",
    "\u2063": "comma",
    "": "",
}


def _speak(node: ET.Element) -> str:
    tag = node.tag.rsplit("}", 1)[-1]
    if tag == "semantics":
        return _speak(node[0])
    if tag in {"mi", "mn", "mtext", "mo"}:
        value = "".join(node.itertext()).strip()
        if tag == "mo":
            return OPERATORS[value]
        return GREEK.get(value, OPERATORS.get(value, value))
    if tag == "mspace":
        return ""
    parts = [_speak(child) for child in node]
    match tag:
        case "math" | "mrow" | "mstyle" | "mtd":
            return " ".join(part for part in parts if part)
        case "mtable" | "mtr" if len(parts) == 1:
            return parts[0]
        case "msub" if len(parts) == 2:
            return f"{parts[0]} sub {parts[1]}"
        case "msup" if len(parts) == 2:
            return f"{parts[0]} superscript {parts[1]}"
        case "msubsup" if len(parts) == 3:
            return f"{parts[0]} sub {parts[1]} superscript {parts[2]}"
        case "mfrac" if len(parts) == 2:
            return f"fraction with numerator {parts[0]} and denominator {parts[1]}, end fraction"
        case "msqrt":
            return f"square root of {' '.join(parts)}, end square root"
        case "munderover" if len(parts) == 3 and parts[0] in {"sum", "product"}:
            return f"{parts[0]} from {parts[1]} to {parts[2]} of"
        case "munder" if len(parts) == 2 and parts[0] in {"sum", "product"}:
            if parts[1].startswith(("belongs to", "equals")):
                raise ValueError("Summation or product is missing an index")
            return f"{parts[0]} over {parts[1]} of"
        case "mfenced" if node.get("separators", ",").strip() in {"", ","}:
            opening = OPERATORS[node.get("open", "(")]
            closing = OPERATORS[node.get("close", ")")]
            return " ".join(part for part in (opening, " comma ".join(parts), closing) if part)
    raise ValueError(f"Unsupported MathML element {tag}")


def speak_mathml(markup: str | None) -> str | None:
    if not markup:
        return None
    try:
        root = DefusedET.fromstring(markup)
        return _speak(root).strip() or None
    except (ET.ParseError, DefusedXmlException, IndexError, KeyError, ValueError, RecursionError):
        return None
