"""
Export der Notenübersichten zum Ausdrucken bzw. für Konferenzen (Issue #5).

Zwei Exporte, beide mit anhakbaren Spalten und Ausgabe als Druckansicht
(Browser-Druck / "Als PDF speichern") oder CSV (Excel/LibreOffice):
- Lernfeld: die Klassen-Notenübersicht eines Lernfelds (Arbeiten, Kategorie-
  Schnitte, Gesamt, Zeugnis-Spalten)
- Konferenzliste: SuS x Lernfelder einer Klasse (berechnet / HJ1 / HJ2) plus
  Anzahl Defizite - die typische Vorlage für die Zeugniskonferenz.

Alles wird nur lokal erzeugt und an den eigenen Browser ausgeliefert.
"""
import csv
import io
from datetime import date

from flask import Blueprint, Response, render_template, request, url_for

from app.models import Klasse, Notenereintrag
from app.noten_logik import gesamtnote
from app.routes.lernfelder import _aktive_schueler, _lernfeld_der_klasse, _uebersicht_daten

bp = Blueprint("export", __name__, url_prefix="/klassen/<int:klasse_id>/export")

# Ab dieser (Dezimal-)Note zählt ein Lernfeld als Defizit (gerundet 5 oder 6).
DEFIZIT_AB = 4.5


def _note_text(v):
    return "" if v is None else f"{v:.1f}".replace(".", ",")


def _note_zelle(v):
    cls = ""
    if v is not None:
        cls = "note--bad" if v >= 5.5 else "note--warn" if v >= 4.5 else ""
    return {"text": _note_text(v) or "–", "csv": _note_text(v), "cls": cls}


def _text_zelle(t):
    return {"text": t or "", "csv": t or "", "cls": "zelle-text"}


def _dateiname(*teile):
    roh = "_".join(t for t in teile if t)
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in roh)


def _ausgabe(fmt, titel, untertitel, kopf, zeilen, dateiname, legende=None):
    if fmt == "csv":
        puffer = io.StringIO()
        w = csv.writer(puffer, delimiter=";")
        w.writerow([k["titel"] for k in kopf])
        for z in zeilen:
            w.writerow([c["csv"] for c in z])
        return Response(
            "﻿" + puffer.getvalue(),  # BOM: Excel erkennt UTF-8 (Umlaute)
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{dateiname}.csv"'},
        )
    return render_template(
        "export/druck.html", titel=titel, untertitel=untertitel, kopf=kopf,
        zeilen=zeilen, legende=legende, stand=date.today(), zurueck=_auswahl_url(),
    )


def _auswahl_url():
    """Zurück zur Spaltenauswahl - mit der bisherigen Auswahl vorbelegt."""
    args = request.args.to_dict(flat=False)
    args.pop("format", None)
    args["neu"] = "0"
    return url_for(request.endpoint, **request.view_args, **args)


def _vorherige_auswahl():
    """None beim ersten Aufruf (-> Standardhaken), sonst die Auswahl aus der URL
    (Rückweg aus der Druckansicht)."""
    if "neu" not in request.args:
        return None
    return {k: request.args.getlist(k) for k in request.args}


# --------------------------------------------------------------------------- #
#  Lernfeld-Notenübersicht
# --------------------------------------------------------------------------- #
@bp.route("/lernfeld/<int:lernfeld_id>")
def lernfeld(klasse_id, lernfeld_id):
    klasse = Klasse.query.get_or_404(klasse_id)
    lf = _lernfeld_der_klasse(klasse_id, lernfeld_id)
    _schueler, spalten, zeilen = _uebersicht_daten(klasse, lf)

    # Alle anhakbaren Spalten: (key, titel, standardmäßig an)
    auswahl = [(sp["key"], sp["titel"], True) for sp in spalten] + [
        ("gesamt", "Gesamt berechnet", True),
        ("hj1", "Zeugnis HJ1", True),
        ("selbst", "Selbsteinschätzung", False),
        ("bem", "Bemerkung", False),
        ("hj2", "Zeugnis HJ2", True),
    ]
    fmt = request.args.get("format")
    if fmt not in ("druck", "csv"):
        return render_template(
            "export/auswahl.html", klasse=klasse, lernfeld=lf, auswahl=auswahl,
            vorher=_vorherige_auswahl(),
        )

    gewaehlt = set(request.args.getlist("spalte"))
    nummern = request.args.get("nummern") == "1"
    kopf = ([{"titel": "Nr."}] if nummern else []) + [{"titel": "Nachname"}, {"titel": "Vorname"}]
    kopf += [{"titel": titel} for key, titel, _ in auswahl if key in gewaehlt]

    tabelle = []
    for i, z in enumerate(zeilen, 1):
        zellen = [_text_zelle(str(i))] if nummern else []
        zellen += [_text_zelle(z["schueler"].nachname), _text_zelle(z["schueler"].vorname)]
        for key, _titel, _ in auswahl:
            if key not in gewaehlt:
                continue
            if key == "gesamt":
                zellen.append(_note_zelle(z["gesamt"]))
            elif key in ("hj1", "hj2"):
                t = z["zeugnis"][key]
                zellen.append({"text": t or "–", "csv": t, "cls": "zeugnis"})
            elif key in ("selbst", "bem"):
                zellen.append(_text_zelle(z["zeugnis"][key]))
            elif key in z["nachschreiben"]:
                t = z["nachschreiben"][key]
                zellen.append({"text": t, "csv": t, "cls": "zelle--nachschreiben"})
            else:
                zellen.append(_note_zelle(z["zellen"][key]))
        tabelle.append(zellen)

    anlass = request.args.get("anlass", "").strip()
    return _ausgabe(
        fmt,
        titel=anlass or "Notenübersicht",
        untertitel=f"{klasse.bezeichnung} – {lf.label}",
        kopf=kopf, zeilen=tabelle,
        dateiname=_dateiname("Noten", klasse.bezeichnung, f"LF{lf.nummer}" if lf.nummer else lf.name),
        legende="Noten ab 4,5 gelb, ab 5,5 rot. „na“/„–“ bei einer Arbeit = kein Ergebnis (nachschreiben).",
    )


# --------------------------------------------------------------------------- #
#  Konferenzliste (alle Lernfelder einer Klasse)
# --------------------------------------------------------------------------- #
_WERTE = [
    ("berechnet", "berechnet", True),
    ("hj1", "HJ1", True),
    ("hj2", "HJ2", False),
]


@bp.route("/konferenz")
def konferenz(klasse_id):
    klasse = Klasse.query.get_or_404(klasse_id)
    lernfelder = sorted(klasse.lernfelder, key=lambda lf: lf.sortkey)

    fmt = request.args.get("format")
    if fmt not in ("druck", "csv"):
        return render_template(
            "export/konferenz_auswahl.html", klasse=klasse, lernfelder=lernfelder,
            werte=_WERTE, defizit_ab=_note_text(DEFIZIT_AB), vorher=_vorherige_auswahl(),
        )

    lf_ids = {int(i) for i in request.args.getlist("lernfeld") if i.isdigit()}
    gewaehlte_lf = [lf for lf in lernfelder if lf.id in lf_ids]
    werte = [w for w in _WERTE if w[0] in request.args.getlist("wert")]
    mit_defiziten = request.args.get("defizite") == "1"
    schueler = _aktive_schueler(klasse)

    # Je Lernfeld: berechnete Gesamtnote + Zeugnisnoten je SuS
    daten = {}  # (lf_id, schueler_id) -> {"berechnet": ..., "hj1": ..., "hj2": ...}
    for lf in gewaehlte_lf:
        je_schueler = {}
        for e in Notenereintrag.query.filter_by(lernfeld_id=lf.id).all():
            je_schueler.setdefault(e.schueler_id, {}).setdefault(e.kategorie_id, []).append(e)
        zeugnis = {z.schueler_id: z for z in lf.zeugnisnoten}
        for s in schueler:
            z = zeugnis.get(s.id)
            daten[(lf.id, s.id)] = {
                "berechnet": gesamtnote(lf, je_schueler.get(s.id, {})),
                "hj1": z.note_hj1 if z else None,
                "hj2": z.note_hj2 if z else None,
            }

    kurz = lambda lf: f"LF {lf.nummer}" if lf.nummer is not None else lf.name  # noqa: E731
    kopf = [{"titel": "Nachname"}, {"titel": "Vorname"}]
    for lf in gewaehlte_lf:
        for key, label, _ in werte:
            titel = kurz(lf) if len(werte) == 1 else f"{kurz(lf)} {label}"
            kopf.append({"titel": titel, "hilfe": lf.label})
    if mit_defiziten:
        kopf.append({"titel": "Defizite", "hilfe": f"Lernfelder mit Note ab {_note_text(DEFIZIT_AB)} (HJ2, sonst HJ1, sonst berechnet)"})

    tabelle = []
    for s in schueler:
        zellen = [_text_zelle(s.nachname), _text_zelle(s.vorname)]
        defizite = 0
        for lf in gewaehlte_lf:
            d = daten[(lf.id, s.id)]
            for key, _label, _ in werte:
                zelle = _note_zelle(d[key])
                if key != "berechnet":
                    zelle["cls"] += " zeugnis"
                zellen.append(zelle)
            massgeblich = next((d[k] for k in ("hj2", "hj1", "berechnet") if d[k] is not None), None)
            if massgeblich is not None and massgeblich >= DEFIZIT_AB:
                defizite += 1
        if mit_defiziten:
            zellen.append({
                "text": str(defizite), "csv": str(defizite),
                "cls": "note--bad" if defizite >= 2 else "note--warn" if defizite else "",
            })
        tabelle.append(zellen)

    anlass = request.args.get("anlass", "").strip()
    legende = "; ".join(f"{kurz(lf)} = {lf.label}" for lf in gewaehlte_lf if lf.nummer is not None)
    legende = (legende + ". " if legende else "") + "Noten ab 4,5 gelb, ab 5,5 rot."
    return _ausgabe(
        fmt,
        titel=anlass or "Konferenzliste",
        untertitel=klasse.bezeichnung,
        kopf=kopf, zeilen=tabelle,
        dateiname=_dateiname("Konferenz", klasse.bezeichnung),
        legende=legende,
    )
