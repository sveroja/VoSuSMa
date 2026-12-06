"""
Feedback pro Klasse (Issue #1): Tafelfotos und/oder oncoo-Kartenabfragen
ablegen und auswerten. Uploads bleiben lokal in der DB; es gibt keinen
direkten Zugriff auf oncoo (siehe app/oncoo.py).
"""
import csv
import io
from datetime import date

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

from app.extensions import db
from app.models import Feedback, FeedbackDatei, FeedbackKarte, Klasse
from app.oncoo import FARBEN, auswertung, karten_aus_datei

bp = Blueprint("feedback", __name__, url_prefix="/klassen/<int:klasse_id>/feedback")

# Erkennung über die ersten Bytes statt über die Dateiendung
_BILD_SIGNATUREN = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def _bild_mimetype(daten: bytes) -> str | None:
    for signatur, mime in _BILD_SIGNATUREN:
        if daten.startswith(signatur):
            return mime
    if daten[:4] == b"RIFF" and daten[8:12] == b"WEBP":
        return "image/webp"
    return None


def _feedback_der_klasse(klasse_id, feedback_id):
    fb = Feedback.query.get_or_404(feedback_id)
    if fb.klasse_id != klasse_id:
        abort(404)
    return fb


def _uploads_uebernehmen(fb) -> tuple[int, int, list[str]]:
    """Fotos + oncoo-Datei aus request.files an das Feedback hängen.
    -> (anzahl_fotos, anzahl_karten, fehler)"""
    fehler, fotos = [], 0
    for datei in request.files.getlist("fotos"):
        if not datei or not datei.filename:
            continue
        daten = datei.read()
        mime = _bild_mimetype(daten)
        if mime is None:
            fehler.append(f"„{datei.filename}“ ist kein JPG/PNG/WebP/GIF-Bild "
                          "(iPhone-HEIC bitte vorher als JPG exportieren).")
            continue
        fb.dateien.append(FeedbackDatei(
            dateiname=datei.filename[:255], mimetype=mime, groesse=len(daten), daten=daten,
        ))
        fotos += 1

    karten = 0
    oncoo = request.files.get("oncoo")
    if oncoo and oncoo.filename:
        texte, fehlertext = karten_aus_datei(oncoo.filename, oncoo.read())
        if fehlertext:
            fehler.append(fehlertext)
        start = max((k.nr for k in fb.karten), default=0)
        for i, k in enumerate(texte, start + 1):
            fb.karten.append(FeedbackKarte(nr=i, text=k["text"], anzahl=k["anzahl"], farbe=k["farbe"]))
        karten = len(texte)
    return fotos, karten, fehler


@bp.route("/")
def liste(klasse_id):
    klasse = Klasse.query.get_or_404(klasse_id)
    return render_template(
        "feedback/liste.html", klasse=klasse, feedbacks=klasse.feedbacks,
        heute=date.today().isoformat(),
    )


@bp.route("/neu", methods=["POST"])
def neu(klasse_id):
    klasse = Klasse.query.get_or_404(klasse_id)
    titel = request.form.get("titel", "").strip()[:150]
    try:
        datum = date.fromisoformat(request.form.get("datum", "").strip())
    except ValueError:
        datum = date.today()
    if not titel:
        flash("Bitte einen Titel angeben (z.B. „Feedback Lernsituation 3“).", "error")
        return redirect(url_for("feedback.liste", klasse_id=klasse.id))

    fb = Feedback(klasse_id=klasse.id, titel=titel, datum=datum,
                  notiz=request.form.get("notiz", "").strip() or None)
    fotos, karten, fehler = _uploads_uebernehmen(fb)
    for f in fehler:
        flash(f, "error")
    if not (fotos or karten or fb.notiz):
        flash("Nichts gespeichert – bitte ein Foto, eine oncoo-Datei oder eine Notiz angeben.", "error")
        return redirect(url_for("feedback.liste", klasse_id=klasse.id))

    db.session.add(fb)
    db.session.commit()
    flash(f"Feedback „{titel}“ gespeichert ({fotos} Foto(s), {karten} Karte(n)).", "success")
    return redirect(url_for("feedback.detail", klasse_id=klasse.id, feedback_id=fb.id))


@bp.route("/<int:feedback_id>")
def detail(klasse_id, feedback_id):
    fb = _feedback_der_klasse(klasse_id, feedback_id)
    return render_template(
        "feedback/detail.html", klasse=fb.klasse, fb=fb, farben=FARBEN,
        auswertung=auswertung(fb.karten) if fb.karten else None,
    )


@bp.route("/<int:feedback_id>/bearbeiten", methods=["POST"])
def bearbeiten(klasse_id, feedback_id):
    """Titel/Datum/Notiz ändern und weitere Fotos bzw. Karten ergänzen."""
    fb = _feedback_der_klasse(klasse_id, feedback_id)
    titel = request.form.get("titel", "").strip()[:150]
    if titel:
        fb.titel = titel
    try:
        fb.datum = date.fromisoformat(request.form.get("datum", "").strip())
    except ValueError:
        pass
    fb.notiz = request.form.get("notiz", "").strip() or None
    fotos, karten, fehler = _uploads_uebernehmen(fb)
    for f in fehler:
        flash(f, "error")
    db.session.commit()
    meldung = "Gespeichert."
    if fotos or karten:
        meldung += f" {fotos} Foto(s), {karten} Karte(n) ergänzt."
    flash(meldung, "success")
    return redirect(url_for("feedback.detail", klasse_id=klasse_id, feedback_id=fb.id))


@bp.route("/<int:feedback_id>/bild/<int:datei_id>")
def bild(klasse_id, feedback_id, datei_id):
    fb = _feedback_der_klasse(klasse_id, feedback_id)
    datei = db.session.get(FeedbackDatei, datei_id)
    if datei is None or datei.feedback_id != fb.id:
        abort(404)
    return Response(
        datei.daten, mimetype=datei.mimetype,
        headers={"Cache-Control": "private, max-age=3600",
                 "Content-Disposition": f'inline; filename="foto-{datei.id}"'},
    )


@bp.route("/<int:feedback_id>/bild/<int:datei_id>/loeschen", methods=["POST"])
def bild_loeschen(klasse_id, feedback_id, datei_id):
    fb = _feedback_der_klasse(klasse_id, feedback_id)
    datei = db.session.get(FeedbackDatei, datei_id)
    if datei is None or datei.feedback_id != fb.id:
        abort(404)
    db.session.delete(datei)
    db.session.commit()
    flash("Foto entfernt.", "success")
    return redirect(url_for("feedback.detail", klasse_id=klasse_id, feedback_id=fb.id))


@bp.route("/<int:feedback_id>/karten/loeschen", methods=["POST"])
def karten_loeschen(klasse_id, feedback_id):
    fb = _feedback_der_klasse(klasse_id, feedback_id)
    fb.karten.clear()
    db.session.commit()
    flash("Alle Karten entfernt.", "success")
    return redirect(url_for("feedback.detail", klasse_id=klasse_id, feedback_id=fb.id))


@bp.route("/<int:feedback_id>/karten.csv")
def karten_csv(klasse_id, feedback_id):
    fb = _feedback_der_klasse(klasse_id, feedback_id)
    puffer = io.StringIO()
    w = csv.writer(puffer, delimiter=";")
    w.writerow(["Nr", "Text", "Anzahl", "Farbe"])
    for k in fb.karten:
        w.writerow([k.nr, k.text, k.anzahl, FARBEN.get(k.farbe, "")])
    name = "".join(c if c.isalnum() or c in "-_" else "_" for c in f"Feedback_{fb.klasse.bezeichnung}_{fb.datum}")
    return Response(
        "﻿" + puffer.getvalue(), mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}.csv"'},
    )


@bp.route("/<int:feedback_id>/loeschen", methods=["POST"])
def loeschen(klasse_id, feedback_id):
    fb = _feedback_der_klasse(klasse_id, feedback_id)
    titel = fb.titel
    db.session.delete(fb)
    db.session.commit()
    flash(f"Feedback „{titel}“ gelöscht.", "success")
    return redirect(url_for("feedback.liste", klasse_id=klasse_id))
