import re
from datetime import date

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from app.extensions import db
from app.models import (
    Klasse,
    Lernfeld,
    Notenereintrag,
    Notenkategorie,
    NotenkategorieGewichtung,
    Schueler,
    SchuelerKlasse,
    Zeugnisnote,
)
from app.gewichtung import gewichte_aus_formular
from app.importe import parse_klausur_liste
from app.noten_logik import gesamtnote, ist_na, kategorie_durchschnitt, note_aus_eintrag, parse_note
from app.stammdaten import STANDARD_NOTENKATEGORIEN

bp = Blueprint("lernfelder", __name__, url_prefix="/klassen/<int:klasse_id>/lernfelder")

_DEFAULT_GEWICHT_JE_SCHLUESSEL = {
    schluessel: gewicht for schluessel, _bezeichnung, gewicht in STANDARD_NOTENKATEGORIEN
}

# Kategorie, die in der Klassenuebersicht als ein Durchschnitts-Wert steht statt
# in Einzelspalten je Arbeit ausgeklappt zu werden (wie mndl. im Excel-"Gesamt").
_KOLLABIERTE_KATEGORIE = "muendlich_sonstige"
# Ab so vielen verschiedenen Bezeichnungen wird auch eine sonst ausklappbare
# Kategorie zusammengefasst, damit die Matrix nicht ausufert.
_MAX_ARBEITEN_SPALTEN = 8


def _lernfeld_der_klasse(klasse_id, lernfeld_id):
    lernfeld = Lernfeld.query.get_or_404(lernfeld_id)
    if lernfeld.klasse_id != klasse_id:
        abort(404)
    return lernfeld


def _aktive_schueler(klasse):
    return (
        Schueler.query.join(SchuelerKlasse)
        .filter(SchuelerKlasse.klasse_id == klasse.id, SchuelerKlasse.aktiv_filter())
        .order_by(Schueler.nachname, Schueler.vorname)
        .all()
    )


def _kategorie_des_lernfelds(lernfeld, kategorie_id):
    kat = db.session.get(Notenkategorie, kategorie_id)
    if kat is None or not any(g.kategorie_id == kat.id for g in lernfeld.gewichtungen):
        abort(404)
    return kat


def _bulk_kategorien(lernfeld):
    """Kategorien fuer die Erfassen-Buttons: mndl./sonstige zuerst, dann nach Gewicht."""
    return [
        g.kategorie
        for g in sorted(
            lernfeld.gewichtungen,
            key=lambda g: (g.kategorie.schluessel != _KOLLABIERTE_KATEGORIE, -g.gewicht),
        )
    ]


def _ist_punkte_kategorie(kategorie):
    """mndl./sonstige -> direkte Note, alles andere -> Punkte (Heuristik wie im Bulk-Dialog)."""
    return kategorie.schluessel != _KOLLABIERTE_KATEGORIE


def _zahl(wert):
    """Float -> Text fuers Eingabefeld (deutsche Kommaschreibweise, ohne ,0)."""
    return "" if wert is None else f"{wert:g}".replace(".", ",")


def _zeugnis_felder(z):
    """Zeugnisnote (oder None) -> Formularwerte der Uebersicht."""
    if z is None:
        return {"hj1": "", "selbst": "", "bem": "", "hj2": ""}
    return {
        "hj1": _zahl(z.note_hj1),
        "selbst": z.selbsteinschaetzung or "",
        "bem": z.bemerkung or "",
        "hj2": _zahl(z.note_hj2),
    }


@bp.route("/")
def liste(klasse_id):
    klasse = Klasse.query.get_or_404(klasse_id)
    lernfelder = sorted(klasse.lernfelder, key=lambda lf: lf.sortkey)
    anzahl_noten = {
        lf.id: Notenereintrag.query.filter_by(lernfeld_id=lf.id).count() for lf in lernfelder
    }
    return render_template(
        "lernfelder/liste.html", klasse=klasse, lernfelder=lernfelder, anzahl_noten=anzahl_noten
    )


def _lernfeld_form_lesen(kategorien, klasse, aktuelles=None):
    """Liest nummer/name/Gewichtungen aus request.form und prueft sie.
    -> (nummer, name, gewichte_prozent, fehler)."""
    name = request.form.get("name", "").strip()
    nummer_roh = request.form.get("nummer", "").strip()
    fehler = []

    if not name:
        fehler.append("Name darf nicht leer sein.")
    elif len(name) > 100:
        fehler.append("Name darf maximal 100 Zeichen lang sein.")
    else:
        andere = Lernfeld.query.filter_by(klasse_id=klasse.id, name=name).first()
        if andere is not None and (aktuelles is None or andere.id != aktuelles.id):
            fehler.append(f"Lernfeld '{name}' existiert in dieser Klasse bereits.")

    nummer = None
    if nummer_roh:
        if nummer_roh.isdigit() and int(nummer_roh) > 0:
            nummer = int(nummer_roh)
        else:
            fehler.append("Lernfeld-Nummer muss eine positive ganze Zahl sein (oder leer bleiben).")

    gewichte_prozent, gewicht_fehler = gewichte_aus_formular(request.form, kategorien)
    fehler.extend(gewicht_fehler)
    return nummer, name, gewichte_prozent, fehler


@bp.route("/neu", methods=["GET", "POST"])
def neu(klasse_id):
    klasse = Klasse.query.get_or_404(klasse_id)
    kategorien = Notenkategorie.query.all()

    if request.method != "POST":
        default_gewichte = {
            kategorie.id: round(_DEFAULT_GEWICHT_JE_SCHLUESSEL.get(kategorie.schluessel, 0.0) * 100)
            for kategorie in kategorien
        }
        return render_template(
            "lernfelder/form.html", klasse=klasse, kategorien=kategorien,
            form={"name": "", "nummer": ""}, gewichte=default_gewichte,
            titel="Lernfeld anlegen",
            hinweis="Zusätzliches Lernfeld nur für diese Klasse. Die reguläre "
                    "Ausstattung kommt beim Klasse-Anlegen aus dem Bildungsgang-Katalog.",
        )

    nummer, name, gewichte_prozent, fehler = _lernfeld_form_lesen(kategorien, klasse)
    if fehler:
        for meldung in fehler:
            flash(meldung, "error")
        return render_template(
            "lernfelder/form.html", klasse=klasse, kategorien=kategorien,
            form={"name": name, "nummer": request.form.get("nummer", "")},
            gewichte=gewichte_prozent, titel="Lernfeld anlegen", hinweis=None,
        ), 400

    lernfeld = Lernfeld(nummer=nummer, name=name, klasse_id=klasse.id)
    db.session.add(lernfeld)
    db.session.flush()
    for kategorie in kategorien:
        db.session.add(NotenkategorieGewichtung(
            lernfeld_id=lernfeld.id, kategorie_id=kategorie.id,
            gewicht=gewichte_prozent[kategorie.id] / 100,
        ))
    db.session.commit()

    flash(f"Lernfeld '{lernfeld.label}' wurde angelegt.", "success")
    return redirect(url_for("klassen.liste", klasse_id=klasse.id))


@bp.route("/<int:lernfeld_id>/bearbeiten", methods=["GET", "POST"])
def bearbeiten(klasse_id, lernfeld_id):
    klasse = Klasse.query.get_or_404(klasse_id)
    lernfeld = _lernfeld_der_klasse(klasse_id, lernfeld_id)
    kategorien = Notenkategorie.query.all()

    if request.method != "POST":
        vorhanden = {g.kategorie_id: round(g.gewicht * 100) for g in lernfeld.gewichtungen}
        return render_template(
            "lernfelder/form.html", klasse=klasse, kategorien=kategorien,
            form={"name": lernfeld.name, "nummer": lernfeld.nummer or ""},
            gewichte={k.id: vorhanden.get(k.id, 0) for k in kategorien},
            titel="Lernfeld bearbeiten",
            hinweis="Änderungen gelten nur für diese Klasse, nicht für den Katalog.",
        )

    nummer, name, gewichte_prozent, fehler = _lernfeld_form_lesen(kategorien, klasse, lernfeld)
    if fehler:
        for meldung in fehler:
            flash(meldung, "error")
        return render_template(
            "lernfelder/form.html", klasse=klasse, kategorien=kategorien,
            form={"name": name, "nummer": request.form.get("nummer", "")},
            gewichte=gewichte_prozent, titel="Lernfeld bearbeiten", hinweis=None,
        ), 400

    lernfeld.nummer = nummer
    lernfeld.name = name
    vorhandene = {g.kategorie_id: g for g in lernfeld.gewichtungen}
    for kategorie in kategorien:
        anteil = gewichte_prozent[kategorie.id] / 100
        if kategorie.id in vorhandene:
            vorhandene[kategorie.id].gewicht = anteil
        else:
            db.session.add(NotenkategorieGewichtung(
                lernfeld_id=lernfeld.id, kategorie_id=kategorie.id, gewicht=anteil,
            ))
    db.session.commit()

    flash(f"Lernfeld '{lernfeld.label}' wurde gespeichert.", "success")
    return redirect(url_for("klassen.liste", klasse_id=klasse.id))


@bp.route("/<int:lernfeld_id>/loeschen", methods=["GET", "POST"])
def loeschen(klasse_id, lernfeld_id):
    lernfeld = _lernfeld_der_klasse(klasse_id, lernfeld_id)
    label = lernfeld.label
    if request.method != "POST":
        anzahl = Notenereintrag.query.filter_by(lernfeld_id=lernfeld.id).count()
        return render_template(
            "lernfelder/loeschen.html", klasse=lernfeld.klasse, lernfeld=lernfeld,
            warnung=f"Das Lernfeld '{label}' wird mit allen {anzahl} Noteneinträgen und "
                    f"den Zeugnis-Spalten gelöscht. Das lässt sich nicht rückgängig machen.",
        )
    if request.form.get("bestaetigung", "").strip() != lernfeld.name:
        flash("Bestätigung stimmte nicht – nichts gelöscht.", "error")
        return redirect(url_for("klassen.liste", klasse_id=klasse_id))
    db.session.delete(lernfeld)  # Gewichtungen + Noteneinträge hängen per Cascade dran
    db.session.commit()
    flash(f"Lernfeld '{label}' wurde mit allen Noteneinträgen gelöscht.", "success")
    return redirect(url_for("klassen.liste", klasse_id=klasse_id))


def _uebersicht_daten(klasse, lernfeld):
    """Spalten + Zeilen der Klassen-Notenübersicht eines Lernfelds - gemeinsam
    genutzt von der Übersicht und dem Export. -> (schueler_liste, spalten, zeilen)"""
    schueler_liste = _aktive_schueler(klasse)

    eintraege = Notenereintrag.query.filter_by(lernfeld_id=lernfeld.id).all()
    zeugnis = {z.schueler_id: z for z in lernfeld.zeugnisnoten}
    eintraege_je_schueler = {}
    for e in eintraege:
        eintraege_je_schueler.setdefault(e.schueler_id, []).append(e)

    # Reihenfolge wie im Excel-"Gesamt": schwerste Kategorie zuerst, Gewicht 0
    # (z.B. Abgabe) am Ende - informativ sichtbar, zählt aber nicht in die Gesamtnote.
    gewichtungen = sorted(
        lernfeld.gewichtungen,
        key=lambda g: (-g.gewicht, g.kategorie.bezeichnung),
    )

    # Spaltenmodell aufbauen
    spalten = []  # {key, titel, typ: 'arbeit'|'schnitt', kategorie_id, gewicht}
    for g in gewichtungen:
        kat = g.kategorie
        kat_eintraege = [e for e in eintraege if e.kategorie_id == kat.id]
        bezeichnungen = sorted({(e.bezeichnung or "").strip() for e in kat_eintraege})
        ausklappen = (
            kat.schluessel != _KOLLABIERTE_KATEGORIE
            and 0 < len(bezeichnungen) <= _MAX_ARBEITEN_SPALTEN
        )
        if ausklappen:
            for bez in bezeichnungen:
                spalten.append({
                    "key": f"{kat.id}:{bez}",
                    "titel": bez or "ohne Bez.",
                    "typ": "arbeit",
                    "kategorie_id": kat.id,
                    "bezeichnung": bez,
                    "gewicht": g.gewicht,
                })
            if len(bezeichnungen) > 1:  # Schnitt-Spalte nur sinnvoll bei mehreren Arbeiten
                spalten.append({
                    "key": f"{kat.id}:_schnitt",
                    "titel": f"{kat.bezeichnung} ⌀",
                    "typ": "schnitt",
                    "kategorie_id": kat.id,
                    "gewicht": g.gewicht,
                })
        else:
            spalten.append({
                "key": f"{kat.id}:_schnitt",
                "titel": kat.bezeichnung,
                "typ": "schnitt",
                "kategorie_id": kat.id,
                "gewicht": g.gewicht,
            })

    zeilen = []
    for schueler in schueler_liste:
        meine = eintraege_je_schueler.get(schueler.id, [])
        je_kategorie = {}
        for e in meine:
            je_kategorie.setdefault(e.kategorie_id, []).append(e)

        zellen = {}
        nachschreiben = {}  # key -> Anzeigetext ("na" | "–") fuer rot markierte Zellen
        for sp in spalten:
            if sp["typ"] == "schnitt":
                wert = kategorie_durchschnitt(je_kategorie.get(sp["kategorie_id"], []))
            else:
                passende = [
                    e for e in je_kategorie.get(sp["kategorie_id"], [])
                    if (e.bezeichnung or "").strip() == sp["bezeichnung"]
                ]
                wert = kategorie_durchschnitt(passende)
                # Einzelarbeit ohne Ergebnis (nicht mitgeschrieben/"na"/fehlt) -> Nachschreiben
                if wert is None:
                    nachschreiben[sp["key"]] = "na" if any(e.abwesend for e in passende) else "–"
            zellen[sp["key"]] = wert

        zeilen.append({
            "schueler": schueler,
            "zellen": zellen,
            "nachschreiben": nachschreiben,
            "gesamt": gesamtnote(lernfeld, je_kategorie),
            "zeugnis": _zeugnis_felder(zeugnis.get(schueler.id)),
        })
    return schueler_liste, spalten, zeilen


@bp.route("/<int:lernfeld_id>/uebersicht")
def uebersicht(klasse_id, lernfeld_id):
    klasse = Klasse.query.get_or_404(klasse_id)
    lernfeld = _lernfeld_der_klasse(klasse_id, lernfeld_id)
    schueler_liste, spalten, zeilen = _uebersicht_daten(klasse, lernfeld)

    kategorien_nach_gewicht = sorted(lernfeld.gewichtungen, key=lambda g: -g.gewicht)
    return render_template(
        "lernfelder/uebersicht.html",
        klasse=klasse,
        lernfeld=lernfeld,
        spalten=spalten,
        zeilen=zeilen,
        schueler_liste=schueler_liste,
        bulk_kategorien=_bulk_kategorien(lernfeld),
        gewicht_info=[(g.kategorie.bezeichnung, round(g.gewicht * 100)) for g in kategorien_nach_gewicht],
        heute=date.today().isoformat(),
    )


@bp.route("/<int:lernfeld_id>/zeugnisnoten", methods=["POST"])
def zeugnisnoten_speichern(klasse_id, lernfeld_id):
    """Zeugnis-Spalten der Klassenuebersicht je SuS: hj1_<id>, selbst_<id>,
    bem_<id>, hj2_<id>. Alle leer = Zeile wird entfernt. Ungueltige Note ->
    alter Wert bleibt, die uebrigen Felder werden trotzdem gespeichert."""
    klasse = Klasse.query.get_or_404(klasse_id)
    lernfeld = _lernfeld_der_klasse(klasse_id, lernfeld_id)
    vorhandene = {z.schueler_id: z for z in lernfeld.zeugnisnoten}

    geaendert = 0
    fehler = []
    for schueler in _aktive_schueler(klasse):
        if f"hj1_{schueler.id}" not in request.form:
            continue
        alt = vorhandene.get(schueler.id)
        z = alt or Zeugnisnote(lernfeld_id=lernfeld.id, schueler_id=schueler.id)
        vorher = (z.note_hj1, z.selbsteinschaetzung, z.bemerkung, z.note_hj2)

        for feld, attr, label in (("hj1", "note_hj1", "HJ1"), ("hj2", "note_hj2", "HJ2")):
            roh = request.form.get(f"{feld}_{schueler.id}", "").strip()
            if not roh:
                setattr(z, attr, None)
                continue
            try:
                setattr(z, attr, parse_note(roh))
            except ValueError:
                fehler.append(f"{schueler.nachname} {label}: {roh}")
        z.selbsteinschaetzung = request.form.get(f"selbst_{schueler.id}", "").strip()[:100] or None
        z.bemerkung = request.form.get(f"bem_{schueler.id}", "").strip() or None

        nachher = (z.note_hj1, z.selbsteinschaetzung, z.bemerkung, z.note_hj2)
        leer = all(v is None for v in nachher)
        if alt is None:
            if not leer:
                db.session.add(z)
                geaendert += 1
        elif leer:
            db.session.delete(alt)
            geaendert += 1
        elif nachher != vorher:
            geaendert += 1

    if geaendert:
        db.session.commit()
        flash(f"Zeugnis-Spalten gespeichert ({geaendert} SuS geändert).", "success")
    if fehler:
        db.session.commit()
        flash("Note nicht übernommen (1,0–6,0 erwartet), alter Wert bleibt: " + ", ".join(fehler), "error")
    if not geaendert and not fehler:
        flash("Keine Änderungen in den Zeugnis-Spalten.", "success")
    return redirect(url_for("lernfelder.uebersicht", klasse_id=klasse_id, lernfeld_id=lernfeld_id))


@bp.route("/<int:lernfeld_id>/kategorie/<int:kategorie_id>")
def kategorie_uebersicht(klasse_id, lernfeld_id, kategorie_id):
    """Eine Ebene tiefer: alle Einzelnoten EINER Kategorie als bearbeitbare
    Matrix (SuS x Erfassung). Spalten = (Datum, Bezeichnung)."""
    klasse = Klasse.query.get_or_404(klasse_id)
    lernfeld = _lernfeld_der_klasse(klasse_id, lernfeld_id)
    kategorie = _kategorie_des_lernfelds(lernfeld, kategorie_id)
    schueler_liste = _aktive_schueler(klasse)
    ist_punkte = _ist_punkte_kategorie(kategorie)

    eintraege = Notenereintrag.query.filter_by(
        lernfeld_id=lernfeld.id, kategorie_id=kategorie.id
    ).all()

    schluessel_liste = sorted({(e.datum, (e.bezeichnung or "").strip()) for e in eintraege})
    spalten = []
    for i, (d, b) in enumerate(schluessel_liste):
        gruppe = [e for e in eintraege if e.datum == d and (e.bezeichnung or "").strip() == b]
        spalten.append({
            "idx": i, "datum": d, "bezeichnung": b,
            "max_punkte": next((e.max_punkte for e in gruppe if e.max_punkte), None),
        })

    eintrag_von = {}
    for e in eintraege:
        i = schluessel_liste.index((e.datum, (e.bezeichnung or "").strip()))
        eintrag_von[(e.schueler_id, i)] = e

    zeilen = []
    for s in schueler_liste:
        zellen, noten = [], []
        for sp in spalten:
            e = eintrag_von.get((s.id, sp["idx"]))
            note = note_aus_eintrag(e) if e is not None else None
            if note is not None:
                noten.append(note)
            if e is None:
                rohwert = ""
            elif e.abwesend:
                rohwert = "na"
            elif ist_punkte:
                rohwert = _zahl(e.erreichte_punkte)
            else:
                rohwert = _zahl(e.manuelle_note if e.manuelle_note is not None else e.note_direkt)
            zellen.append({
                "eintrag": e, "note": note, "rohwert": rohwert, "idx": sp["idx"],
                "kommentar": (e.kommentar or "") if e is not None else "",
            })
        zeilen.append({
            "schueler": s, "zellen": zellen,
            "schnitt": round(sum(noten) / len(noten), 2) if noten else None,
        })

    return render_template(
        "lernfelder/kategorie_uebersicht.html",
        klasse=klasse, lernfeld=lernfeld, kategorie=kategorie, ist_punkte=ist_punkte,
        spalten=spalten, zeilen=zeilen, schueler_liste=schueler_liste,
        bulk_kategorien=[kategorie], heute=date.today().isoformat(),
    )


@bp.route("/<int:lernfeld_id>/kategorie/<int:kategorie_id>/speichern", methods=["POST"])
def kategorie_speichern(klasse_id, lernfeld_id, kategorie_id):
    lernfeld = _lernfeld_der_klasse(klasse_id, lernfeld_id)
    kategorie = _kategorie_des_lernfelds(lernfeld, kategorie_id)
    ist_punkte = _ist_punkte_kategorie(kategorie)
    zurueck = redirect(url_for(
        "lernfelder.kategorie_uebersicht",
        klasse_id=klasse_id, lernfeld_id=lernfeld_id, kategorie_id=kategorie_id,
    ))

    # Spalten-Metadaten (Datum/Bezeichnung/Max je Spaltenindex) aus hidden fields
    spalten = {}
    for key, val in request.form.items():
        if not key.startswith("sp_datum_"):
            continue
        i = key[len("sp_datum_"):]
        try:
            d = date.fromisoformat(val.strip())
        except ValueError:
            continue
        mp_roh = request.form.get(f"sp_max_{i}", "").strip().replace(",", ".")
        spalten[i] = (
            d,
            request.form.get(f"sp_bez_{i}", "").strip() or None,
            float(mp_roh) if mp_roh else None,
        )

    def _wert(roh):
        roh = roh.strip().replace(",", ".")
        if ist_punkte:
            v = float(roh)
            if v < 0:
                raise ValueError
            return v
        return parse_note(roh)

    def _kommentar(key):
        return request.form.get(key, "").strip()[:255] or None

    geaendert = geloescht = angelegt = 0
    fehler = []

    for key in list(request.form):
        if key.startswith("e_") and key[2:].isdigit():
            e = db.session.get(Notenereintrag, int(key[2:]))
            if e is None or e.lernfeld_id != lernfeld.id or e.kategorie_id != kategorie.id:
                continue
            roh = request.form[key].strip()
            neuer_kommentar = _kommentar(f"ek_{e.id}")

            if not roh:
                db.session.delete(e)
                geloescht += 1
                continue

            geaendert_hier = False
            if e.kommentar != neuer_kommentar:
                e.kommentar = neuer_kommentar
                geaendert_hier = True

            if ist_na(roh):
                if not e.abwesend:
                    e.abwesend = True
                    e.erreichte_punkte = e.note_direkt = e.manuelle_note = None
                    geaendert_hier = True
            else:
                try:
                    v = _wert(roh)
                except ValueError:
                    fehler.append(roh)
                    continue
                if e.abwesend:
                    e.abwesend = False
                    geaendert_hier = True
                if ist_punkte:
                    if e.erreichte_punkte != v:
                        e.erreichte_punkte = v
                        geaendert_hier = True
                elif e.manuelle_note is not None:
                    if e.manuelle_note != v:
                        e.manuelle_note = v
                        geaendert_hier = True
                elif e.note_direkt != v:
                    e.note_direkt = v
                    geaendert_hier = True

            if geaendert_hier:
                geaendert += 1

        elif key.startswith("n_") and request.form[key].strip():
            teile = key.split("_", 2)
            if len(teile) != 3 or teile[1] not in spalten or not teile[2].isdigit():
                continue
            d, bez, mp = spalten[teile[1]]
            roh = request.form[key]
            neu = Notenereintrag(
                schueler_id=int(teile[2]), lernfeld_id=lernfeld.id,
                kategorie_id=kategorie.id, datum=d, bezeichnung=bez,
                kommentar=_kommentar(f"nk_{teile[1]}_{teile[2]}"),
            )
            if ist_na(roh):
                neu.abwesend = True
                if ist_punkte:
                    neu.max_punkte = mp
            else:
                try:
                    v = _wert(roh)
                except ValueError:
                    fehler.append(roh.strip())
                    continue
                if ist_punkte:
                    neu.erreichte_punkte = v
                    neu.max_punkte = mp
                else:
                    neu.note_direkt = v
            db.session.add(neu)
            angelegt += 1

    if geaendert or geloescht or angelegt:
        db.session.commit()
        flash(
            f"Gespeichert – {geaendert} geändert, {angelegt} neu, {geloescht} gelöscht.",
            "success",
        )
    if fehler:
        erwartet = "Punkte ≥ 0" if ist_punkte else "Note 1,0–6,0"
        flash(f"Übersprungen (ungültig, {erwartet}): " + ", ".join(fehler), "error")
    if not (geaendert or geloescht or angelegt or fehler):
        flash("Keine Änderungen.", "success")
    return zurueck


def _name_teile(name):
    return {t for t in re.split(r"[\s\-]+", name.casefold()) if t}


def _sus_finder(aktive):
    """Zuordnung CSV-Zeile -> SuS der Klasse, primaer ueber den NACHNAMEN (Issue #4:
    im LMS stehen oft andere Vornamen/Rufnamen). Reihenfolge:
    1. Nachname eindeutig in der Klasse -> Treffer (Vorname egal)
    2. Nachname mehrfach -> Vorname entscheidet, sonst manuelle Zuordnung
    3. Doppelnamen ("Müller-Schmidt" vs. "Müller"): eindeutiger Teil-Treffer
    -> Funktion (nachname, vorname) -> (schueler | None, hinweis | None)."""
    je_nachname = {}
    for s in aktive:
        je_nachname.setdefault(s.nachname.strip().casefold(), []).append(s)

    def finde(nachname, vorname):
        nn, vn = nachname.strip().casefold(), (vorname or "").strip().casefold()
        kandidaten = je_nachname.get(nn, [])
        if len(kandidaten) > 1:
            passend = [s for s in kandidaten if s.vorname.strip().casefold() == vn]
            if len(passend) == 1:
                return passend[0], None
            return None, f"Nachname {len(kandidaten)}× in der Klasse – bitte zuordnen"
        if not kandidaten:
            teile = _name_teile(nachname)
            kandidaten = [s for s in aktive if teile and teile & _name_teile(s.nachname)]
            if len(kandidaten) != 1:
                return None, None
            s = kandidaten[0]
            return s, f"Teil-Treffer Nachname: {s.nachname}, {s.vorname}"
        s = kandidaten[0]
        if vn and s.vorname.strip().casefold() != vn:
            return s, f"Vorname abweichend (VoSuSMa: {s.vorname})"
        return s, None

    return finde


def _wert_pruefen(rohwert, ist_punkte):
    """rohwert (dt. Komma erlaubt) -> float | Fehlertext. Bei Note via parse_note,
    bei Punkten als float >= 0."""
    roh = (rohwert or "").strip().replace(",", ".")
    try:
        if ist_punkte:
            v = float(roh)
            if v < 0:
                return None, "Punkte < 0"
            return v, None
        return parse_note(roh), None
    except ValueError:
        return None, ("keine Zahl" if ist_punkte else "keine Note 1,0–6,0")


@bp.route("/<int:lernfeld_id>/klausur-import", methods=["GET", "POST"])
def klausur_import(klasse_id, lernfeld_id):
    """Noten/Punkte einer Kategorie aus einer CSV (Nachname;Vorname;Wert)
    einlesen - Zuordnung der SuS über Namensabgleich in der Klasse."""
    klasse = Klasse.query.get_or_404(klasse_id)
    lernfeld = _lernfeld_der_klasse(klasse_id, lernfeld_id)
    kategorien = _bulk_kategorien(lernfeld)

    def _render_form(**extra):
        return render_template(
            "lernfelder/klausur_import.html", klasse=klasse, lernfeld=lernfeld,
            kategorien=kategorien, heute=date.today().isoformat(), **extra,
        )

    if request.method != "POST":
        return _render_form()

    erlaubte = {g.kategorie_id for g in lernfeld.gewichtungen}
    kat_roh = request.form.get("kategorie_id", "")
    kategorie = Notenkategorie.query.get(int(kat_roh)) if kat_roh.isdigit() else None
    if kategorie is None or kategorie.id not in erlaubte:
        flash("Bitte eine gültige Kategorie wählen.", "error")
        return _render_form(), 400

    ist_punkte = _ist_punkte_kategorie(kategorie)
    max_roh = request.form.get("max_punkte", "").strip().replace(",", ".")
    max_punkte = None
    if max_roh:
        try:
            max_punkte = float(max_roh)
        except ValueError:
            max_punkte = 0
        if max_punkte <= 0:
            flash("Bitte eine gültige Maximalpunktzahl (> 0) angeben.", "error")
            return _render_form(), 400

    try:
        datum = date.fromisoformat(request.form.get("datum", "").strip())
    except ValueError:
        datum = date.today()
    bezeichnung = request.form.get("bezeichnung", "").strip() or None

    datei = request.files.get("csv_datei")
    if not datei or not datei.filename:
        flash("Bitte eine Datei auswählen.", "error")
        return _render_form(), 400

    zeilen, warnungen, max_aus_csv = parse_klausur_liste(datei.read())
    for w in warnungen:
        flash(w, "error")
    if not zeilen:
        return _render_form(), 400

    if ist_punkte:
        # Moodle "Bewertung/100": Max. Punkte aus dem Spaltenkopf, wenn das Feld leer blieb
        if max_punkte is None:
            max_punkte = max_aus_csv
        elif max_aus_csv is not None and max_aus_csv != max_punkte:
            flash(
                f"Hinweis: Die CSV nennt {_zahl(max_aus_csv)} Max. Punkte, verwendet wird "
                f"deine Eingabe {_zahl(max_punkte)}.", "error",
            )
        if max_punkte is None:
            flash("Bitte die Maximalpunktzahl angeben (die CSV enthält keine "
                  "Moodle-Spalte „Bewertung/…“).", "error")
            return _render_form(), 400

    aktive = _aktive_schueler(klasse)
    finde_sus = _sus_finder(aktive)

    def _rang(zeile):
        """Besserer Versuch gewinnt: mehr Punkte bzw. kleinere Note; Ergebnis schlägt "-"."""
        if zeile["num"] is None:
            return float("-inf")
        return zeile["num"] if ist_punkte else -zeile["num"]

    bester = {}  # schueler_id -> Zeile mit dem besten Versuch (Moodle: mehrere Versuche je SuS)
    for z in zeilen:
        z["nachschreiben_markiert"] = False
        if z["fehler"]:
            z["status"] = "fehler: " + ", ".join(z["fehler"])
            continue
        s, z["hinweis"] = finde_sus(z["nachname"], z["vorname"])
        if s is None:
            # manuelle Zuordnung per Dropdown in der Vorschau (z.B. anderer Name in Moodle)
            if z["nachschreiben"]:
                z["wert_tsv"] = "na"
            else:
                _num, wfehler = _wert_pruefen(z["wert"], ist_punkte)
                if wfehler:
                    z["status"] = f"kein SuS-Treffer, ungültig ({wfehler})"
                    continue
                z["wert_tsv"] = z["wert"]
            z["status"] = z["hinweis"] or "kein SuS-Treffer in der Klasse"
            z["hinweis"] = None
            z["zuordnen"] = True
            continue
        z["schueler"] = s
        if z["nachschreiben"]:
            z["status"] = "nachschreiben"
            z["num"] = None
        else:
            num, wfehler = _wert_pruefen(z["wert"], ist_punkte)
            if wfehler:
                z["status"] = f"ungültig ({wfehler})"
                continue
            z["status"] = "ok"
            z["num"] = num
        alt = bester.get(s.id)
        if alt is None:
            bester[s.id] = z
            continue
        verlierer = z if _rang(z) <= _rang(alt) else alt
        if verlierer is alt:
            bester[s.id] = z
        verlierer["status"] = "weiterer Versuch – nicht übernommen"

    treffer = [z for z in bester.values() if z["status"] == "ok"]
    nachschreiben = [z for z in bester.values() if z["status"] == "nachschreiben"]
    for z in nachschreiben:
        z["nachschreiben_markiert"] = True

    # SuS der Klasse, die in der CSV gar nicht vorkommen (Moodle-Export "nur mit Versuchen")
    fehlende = [s for s in aktive if s.id not in bester]
    for s in fehlende:
        zeilen.append({
            "nachname": s.nachname, "vorname": s.vorname, "wert": "",
            "status": "nachschreiben", "fehlt_in_csv": True,
            "nachschreiben_markiert": True, "schueler": s,
        })

    tsv = "schueler_id\twert\n" + "\n".join(
        [f"{z['schueler'].id}\t{z['wert']}" for z in treffer]
        + [f"{z['schueler'].id}\tna" for z in nachschreiben]
        + [f"{s.id}\tna" for s in fehlende]
    )

    return render_template(
        "lernfelder/klausur_import_vorschau.html",
        klasse=klasse, lernfeld=lernfeld, kategorie=kategorie, ist_punkte=ist_punkte,
        zeilen=zeilen, anzahl_ok=len(treffer),
        anzahl_nachschreiben=len(nachschreiben) + len(fehlende),
        anzahl_zuordnen=sum(1 for z in zeilen if z.get("zuordnen")),
        zuordnung_kandidaten=fehlende,  # noch keiner CSV-Zeile zugeordnete SuS
        max_punkte=max_punkte, max_aus_csv=max_aus_csv,
        hidden={
            "kategorie_id": kategorie.id,
            "modus": "punkte" if ist_punkte else "note",
            "max_punkte": max_punkte or "",
            "datum": datum.isoformat(),
            "bezeichnung": bezeichnung or "",
            "tsv": tsv,
        },
    )


@bp.route("/<int:lernfeld_id>/klausur-import/anlegen", methods=["POST"])
def klausur_import_anlegen(klasse_id, lernfeld_id):
    lernfeld = _lernfeld_der_klasse(klasse_id, lernfeld_id)

    erlaubte = {g.kategorie_id for g in lernfeld.gewichtungen}
    kat_roh = request.form.get("kategorie_id", "")
    kategorie = Notenkategorie.query.get(int(kat_roh)) if kat_roh.isdigit() else None
    if kategorie is None or kategorie.id not in erlaubte:
        flash("Ungültige Kategorie.", "error")
        return redirect(url_for("lernfelder.uebersicht", klasse_id=klasse_id, lernfeld_id=lernfeld_id))

    ist_punkte = request.form.get("modus") == "punkte"
    max_roh = request.form.get("max_punkte", "").strip().replace(",", ".")
    max_punkte = float(max_roh) if max_roh else None
    try:
        datum = date.fromisoformat(request.form.get("datum", "").strip())
    except ValueError:
        datum = date.today()
    bezeichnung = request.form.get("bezeichnung", "").strip() or None
    nachschreiben_eintragen = request.form.get("nachschreiben_eintragen") == "on"

    werte = {}  # schueler_id -> Rohwert ("na" = nachschreiben)
    for roh in request.form.get("tsv", "").split("\n")[1:]:
        teile = roh.split("\t")
        if len(teile) == 2 and teile[0].isdigit():
            werte[int(teile[0])] = teile[1].strip()

    # Manuelle Zuordnungen aus der Vorschau (zuordnung_<i> = schueler_id, zwert_<i> = Wert):
    # ersetzen den "nachschreiben"-Platzhalter der gewählten SuS.
    erlaubte_sus = {s.id for s in _aktive_schueler(lernfeld.klasse)}
    doppelt = []
    for key in request.form:
        if not key.startswith("zuordnung_"):
            continue
        sid_roh = request.form[key].strip()
        if not sid_roh.isdigit() or int(sid_roh) not in erlaubte_sus:
            continue
        sid = int(sid_roh)
        wert = request.form.get("zwert_" + key[len("zuordnung_"):], "").strip()
        if not wert:
            continue
        if sid in werte and not ist_na(werte[sid]):
            doppelt.append(db.session.get(Schueler, sid).nachname)
            continue
        werte[sid] = wert
    if doppelt:
        flash("Mehrfach zugeordnet, nur erste Zeile übernommen: " + ", ".join(doppelt), "error")

    gespeichert = nachschreiben = 0
    for sid, wert in werte.items():
        eintrag = Notenereintrag(
            schueler_id=sid, lernfeld_id=lernfeld.id, kategorie_id=kategorie.id,
            datum=datum, bezeichnung=bezeichnung,
        )
        if ist_na(wert):
            # nicht mitgeschrieben -> "na"-Eintrag, erscheint in der Übersicht rot
            if not nachschreiben_eintragen:
                continue
            eintrag.abwesend = True
            eintrag.max_punkte = max_punkte if ist_punkte else None
            eintrag.kommentar = "nachschreiben"
            db.session.add(eintrag)
            nachschreiben += 1
            continue
        num, wfehler = _wert_pruefen(wert, ist_punkte)
        if wfehler:
            continue
        if ist_punkte:
            eintrag.erreichte_punkte = num
            eintrag.max_punkte = max_punkte
        else:
            eintrag.note_direkt = num
        db.session.add(eintrag)
        gespeichert += 1

    if gespeichert or nachschreiben:
        db.session.commit()
        meldung = f"{gespeichert} Noteneinträge aus der CSV übernommen."
        if nachschreiben:
            meldung += f" {nachschreiben} SuS als „nachschreiben“ (na) markiert."
        flash(meldung, "success")
    else:
        flash("Nichts übernommen.", "error")
    return redirect(url_for("lernfelder.uebersicht", klasse_id=klasse_id, lernfeld_id=lernfeld_id))


@bp.route("/<int:lernfeld_id>/noten-bulk", methods=["POST"])
def noten_bulk(klasse_id, lernfeld_id):
    """Schnelle Erfassung vieler Einzelnoten direkt aus der Klassenübersicht:
    ein Wert je SuS, gemeinsames Datum/Bezeichnung/Kategorie. Modus 'note' =
    direkte Note, Modus 'punkte' = erreichte Punkte auf gemeinsame Maximalpunkte."""
    lernfeld = _lernfeld_der_klasse(klasse_id, lernfeld_id)
    klasse = Klasse.query.get_or_404(klasse_id)

    weiter = request.form.get("weiter", "")
    ziel = weiter if weiter.startswith(f"/klassen/{klasse_id}/lernfelder/{lernfeld_id}/") else \
        url_for("lernfelder.uebersicht", klasse_id=klasse_id, lernfeld_id=lernfeld_id)
    zurueck = redirect(ziel)

    erlaubte_kategorie_ids = {g.kategorie_id for g in lernfeld.gewichtungen}
    kategorie = None
    if request.form.get("kategorie_id", "").isdigit():
        kid = int(request.form["kategorie_id"])
        if kid in erlaubte_kategorie_ids:
            kategorie = Notenkategorie.query.get(kid)
    if kategorie is None:
        flash("Bitte eine gültige Kategorie wählen.", "error")
        return zurueck

    modus = request.form.get("modus", "note")
    max_punkte = None
    if modus == "punkte":
        try:
            max_punkte = float(request.form.get("max_punkte", "").strip().replace(",", "."))
        except ValueError:
            max_punkte = 0
        if max_punkte <= 0:
            flash("Bitte eine gültige Maximalpunktzahl (> 0) angeben.", "error")
            return zurueck

    try:
        datum = date.fromisoformat(request.form.get("datum", "").strip())
    except ValueError:
        datum = date.today()
    bezeichnung = request.form.get("bezeichnung", "").strip() or None

    gespeichert = 0
    fehler = []
    for schueler in _aktive_schueler(klasse):
        rohwert = request.form.get(f"wert_{schueler.id}", "").strip()
        kommentar = request.form.get(f"kommentar_{schueler.id}", "").strip()[:255] or None
        if not rohwert:
            continue
        eintrag = Notenereintrag(
            schueler_id=schueler.id,
            lernfeld_id=lernfeld.id,
            kategorie_id=kategorie.id,
            datum=datum,
            bezeichnung=bezeichnung,
            kommentar=kommentar,
        )
        if ist_na(rohwert):
            eintrag.abwesend = True
            if modus == "punkte":
                eintrag.max_punkte = max_punkte
        elif modus == "punkte":
            try:
                punkte = float(rohwert.replace(",", "."))
                if punkte < 0:
                    raise ValueError
            except ValueError:
                fehler.append(rohwert)
                continue
            eintrag.erreichte_punkte = punkte
            eintrag.max_punkte = max_punkte
        else:
            try:
                eintrag.note_direkt = parse_note(rohwert)
            except ValueError:
                fehler.append(rohwert)
                continue
        db.session.add(eintrag)
        gespeichert += 1

    if gespeichert:
        db.session.commit()
        flash(f"{gespeichert} Eintrag/Einträge gespeichert.", "success")
    if fehler:
        erwartet = "Punkte ≥ 0" if modus == "punkte" else "Note 1,0–6,0"
        flash(f"Nicht gespeichert (ungültig, {erwartet} erwartet): " + ", ".join(fehler), "error")
    if not gespeichert and not fehler:
        flash("Nichts eingetragen.", "error")

    return zurueck
