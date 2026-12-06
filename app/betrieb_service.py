"""
Dubletten-Erkennung und Zusammenfuehren von Ausbildungsbetrieben (Issue #2).

Betriebsnamen kommen aus verschiedenen Quellen (NOBO, eigene CSV, Hand-
eingabe) und unterscheiden sich oft nur in Rechtsform, Gross-/Kleinschreibung
oder Satzzeichen ("Muster GmbH" / "Muster GmbH & Co. KG" / "muster gmbh").
name_schluessel() bildet daraus einen Vergleichsschluessel.
"""
import re

from app.extensions import db
from app.models import Betrieb, Schueler

# Rechtsform-/Fuellwoerter, die fuer den Vergleich wegfallen
_RECHTSFORMEN = {
    "gmbh", "mbh", "ag", "kg", "kgaa", "ohg", "gbr", "ug", "se", "ek", "ev",
    "co", "und", "haftungsbeschränkt", "haftungsbeschraenkt", "inh", "inhaber",
}


def name_schluessel(name: str) -> str:
    """'Muster GmbH & Co. KG' -> 'muster'. Leerer Schluessel (Name besteht nur
    aus Rechtsform) faellt auf den kleingeschriebenen Originalnamen zurueck."""
    text = (name or "").casefold()
    text = text.replace("e.k.", "ek").replace("e.v.", "ev")
    woerter = [w for w in re.split(r"[^\w]+", text) if w and w not in _RECHTSFORMEN]
    return " ".join(woerter) or (name or "").strip().casefold()


def dubletten_gruppen(betriebe) -> list[list[Betrieb]]:
    """Gruppen mit gleichem Vergleichsschluessel (>= 2 Betriebe), nach Name sortiert."""
    gruppen = {}
    for b in betriebe:
        gruppen.setdefault(name_schluessel(b.name), []).append(b)
    return sorted(
        (sorted(g, key=lambda b: b.name.casefold()) for g in gruppen.values() if len(g) > 1),
        key=lambda g: g[0].name.casefold(),
    )


def zusammenfuehren(ziel: Betrieb, quellen: list[Betrieb]) -> int:
    """Haengt alle SuS der Quell-Betriebe an den Ziel-Betrieb, fuellt leere
    Kontaktfelder des Ziels aus den Quellen auf und loescht die Quellen.
    Kein Commit. -> Anzahl umgehaengter SuS."""
    umgehaengt = 0
    for q in quellen:
        if q.id == ziel.id:
            continue
        umgehaengt += Schueler.query.filter_by(betrieb_id=q.id).update(
            {"betrieb_id": ziel.id}, synchronize_session=False
        )
        for feld in ("ansprechpartner", "email", "telefon"):
            if not getattr(ziel, feld) and getattr(q, feld):
                setattr(ziel, feld, getattr(q, feld))
        ziel.aktiv = ziel.aktiv or q.aktiv
        # Bereits geladene q.schueler-Collection ist nach dem Bulk-Update veraltet -
        # ohne expire wuerde delete() deren betrieb_id auf NULL setzen.
        db.session.expire(q, ["schueler"])
        db.session.delete(q)
    db.session.flush()
    db.session.expire_all()
    return umgehaengt
