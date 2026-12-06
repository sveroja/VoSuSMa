"""
Karten einer oncoo-Kartenabfrage aus der lokal gespeicherten Pinnwand lesen
und auswerten (Issue #1).

Portierung von eduscripts/oncoo-export/oncoo_export.py - aber ohne
BeautifulSoup, nur mit html.parser aus der Standardbibliothek (keine neue
Abhängigkeit). Ablauf für die Lehrkraft:
1. Pinnwand der Kartenabfrage in der Lehreransicht öffnen
2. Strg+S -> "Webseite, komplett" (oder "nur HTML")
3. die .html-Datei in VoSuSMa hochladen
Es gibt bewusst keinen Abruf direkt bei oncoo (Datenschutz, keine externen
Netzwerkaufrufe). Alternativ wird die CSV des eduscripts-Tools (Nr;Text)
oder eine Textdatei (eine Karte je Zeile) akzeptiert.
"""
import csv
import io
import re
from collections import Counter
from html.parser import HTMLParser

KARTE = re.compile(r"(karte|card|note|zettel|sticky)", re.I)

_VOID = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
    "param", "source", "track", "wbr",
}
# textarea: oncoo legt in jede Karte eine Bearbeitungs-Kopie des Texts -> sonst doppelt
_IGNORIEREN = {"script", "style", "noscript", "template", "textarea"}

# Kartenfarben in oncoo (CSS-Klasse an div.karte) -> Anzeigename
FARBEN = {
    "gelb": "Gelb", "rosa": "Rosa", "blau": "Blau", "gruen": "Grün", "rot": "Rot",
    "weiss": "Weiß", "orange": "Orange", "lila": "Lila", "grau": "Grau",
}


class _Knoten:
    __slots__ = ("tag", "klassen", "kinder", "eltern")

    def __init__(self, tag, klassen, eltern):
        self.tag, self.klassen, self.eltern = tag, klassen, eltern
        self.kinder = []  # _Knoten oder str

    def ist_karte(self):
        return any(KARTE.search(k) for k in self.klassen)

    def typ(self):
        return self.tag + " " + " ".join(k for k in self.klassen if KARTE.search(k))

    def text(self):
        teile = []

        def sammeln(k):
            for c in k.kinder:
                if isinstance(c, str):
                    teile.append(c)
                else:
                    sammeln(c)
                    teile.append(" ")

        sammeln(self)
        return " ".join(" ".join(teile).split())

    def alle(self):
        for c in self.kinder:
            if isinstance(c, _Knoten):
                yield c
                yield from c.alle()

    def finde(self, klasse):
        return next((k for k in self.alle() if klasse in k.klassen), None)


class _BaumBauer(HTMLParser):
    """Minimaler DOM-Aufbau, tolerant gegenüber nicht geschlossenen Tags."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.wurzel = _Knoten("#root", [], None)
        self.aktuell = self.wurzel
        self.ignorieren = 0

    def handle_starttag(self, tag, attrs):
        if tag in _IGNORIEREN:
            self.ignorieren += 1
            return
        if self.ignorieren:
            return
        klassen = (dict(attrs).get("class") or "").split()
        knoten = _Knoten(tag, klassen, self.aktuell)
        self.aktuell.kinder.append(knoten)
        if tag not in _VOID:
            self.aktuell = knoten

    def handle_startendtag(self, tag, attrs):
        if not self.ignorieren and tag not in _IGNORIEREN:
            klassen = (dict(attrs).get("class") or "").split()
            self.aktuell.kinder.append(_Knoten(tag, klassen, self.aktuell))

    def handle_endtag(self, tag):
        if tag in _IGNORIEREN:
            self.ignorieren = max(0, self.ignorieren - 1)
            return
        if self.ignorieren or tag in _VOID:
            return
        k = self.aktuell
        while k is not None and k.tag != tag:
            k = k.eltern
        if k is not None and k.eltern is not None:
            self.aktuell = k.eltern

    def handle_data(self, data):
        if not self.ignorieren and data.strip():
            self.aktuell.kinder.append(data)


def _decode(rohdaten: bytes) -> str:
    for kodierung in ("utf-8-sig", "cp1252"):
        try:
            return rohdaten.decode(kodierung)
        except UnicodeDecodeError:
            continue
    return rohdaten.decode("utf-8", errors="replace")


def _karte(text, anzahl=1, farbe=None):
    return {"text": text, "anzahl": max(1, anzahl), "farbe": farbe}


def karten_aus_html(html: str) -> list[dict]:
    """-> Liste von {text, anzahl, farbe}.

    oncoo-Pinnwand (Stand 12/2026): div.karte.<farbe> mit p.inhalt (Text),
    textarea.textedit (Kopie, ignoriert), p.haeufigkeit (wie oft genannt)
    und einem Bedienmenue. Wird dieses Muster gefunden, gilt es exakt.
    Sonst Fallback wie im eduscripts-Skript: innerste Elemente mit
    Karten-Klasse, die häufigste Kombination aus Tag + Klasse gewinnt."""
    bauer = _BaumBauer()
    bauer.feed(html)
    bauer.close()

    oncoo = [k for k in bauer.wurzel.alle() if "karte" in k.klassen and k.finde("inhalt")]
    if oncoo:
        karten = []
        for k in oncoo:
            text = k.finde("inhalt").text()
            if not text:
                continue
            h = k.finde("haeufigkeit")
            anzahl = int(h.text()) if h is not None and h.text().isdigit() else 1
            farbe = next((c for c in k.klassen if c in FARBEN), None)
            karten.append(_karte(text, anzahl, farbe))
        return karten

    kandidaten = [
        k for k in bauer.wurzel.alle()
        if k.ist_karte() and not any(c.ist_karte() for c in k.alle())
    ]
    if not kandidaten:
        return []
    haeufigster = Counter(k.typ() for k in kandidaten).most_common(1)[0][0]
    return [_karte(t) for t in (k.text() for k in kandidaten if k.typ() == haeufigster) if t]


def karten_aus_datei(dateiname: str, rohdaten: bytes) -> tuple[list[dict], str | None]:
    """-> (karten als {text, anzahl, farbe}, fehlertext). HTML (oncoo-Pinnwand),
    CSV (Nr;Text aus dem eduscripts-Tool, optional Anzahl/Farbe) oder TXT
    (eine Karte je Zeile)."""
    text = _decode(rohdaten)
    endung = dateiname.rsplit(".", 1)[-1].lower() if "." in dateiname else ""

    if endung in ("html", "htm", "mhtml") or text.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        karten = karten_aus_html(text)
        if not karten:
            return [], ("In der HTML-Datei wurden keine Karten gefunden – ist das die "
                        "gespeicherte Pinnwand aus der Lehreransicht?")
        return karten, None

    if endung == "csv":
        zeilen = list(csv.reader(io.StringIO(text), delimiter=";" if ";" in text.split("\n", 1)[0] else ","))
        if not zeilen:
            return [], "Die CSV-Datei ist leer."
        kopf = [k.strip().lower() for k in zeilen[0]]
        if "text" in kopf:
            i = kopf.index("text")
            ia = next((kopf.index(n) for n in ("anzahl", "häufigkeit", "haeufigkeit") if n in kopf), None)
            jf = kopf.index("farbe") if "farbe" in kopf else None

            def feld(z, j):
                return z[j].strip() if j is not None and len(z) > j else ""

            karten = []
            for z in zeilen[1:]:
                if feld(z, i):
                    anz = feld(z, ia)
                    farbe = feld(z, jf).lower()
                    farbe = next((k for k, v in FARBEN.items() if farbe in (k, v.lower())), None)
                    karten.append(_karte(feld(z, i), int(anz) if anz.isdigit() else 1, farbe))
        else:
            karten = [_karte(" ".join(z).strip()) for z in zeilen if any(c.strip() for c in z)]
        return karten, None if karten else "Keine Karten in der CSV gefunden."

    karten = [_karte(z.strip()) for z in text.splitlines() if z.strip()]
    return karten, None if karten else "Die Datei enthält keine Karten."


# Häufige deutsche Füllwörter - fliegen aus der Wort-Auswertung raus
_STOPPWOERTER = set("""
aber alle allem allen aller alles als also am an ander andere anderem anderen
anderer anderes auch auf aus bei bin bis bist da damit dann das dass dein deine
dem den denn der des dessen deshalb die dies diese diesem diesen dieser dieses
doch dort du durch ein eine einem einen einer eines einige er es etwas euch
euer eure für gegen gewesen hab habe haben hat hatte hätte ich ihr ihre ihm ihn
im in indem ins ist ja jede jedem jeden jeder jedes jetzt kann kein keine
können könnte man manche mehr mein meine mich mir mit muss musste nach nicht
nichts noch nun nur ob oder ohne sehr sein seine sich sie sind so solche soll
sollte sondern sonst über um und uns unser unsere unter viel vom von vor war
waren warum was weil welche welchem welchen welcher welches wenn wer werde
werden wie wieder will wir wird wo wurde würde zu zum zur zwar zwischen
mal ganz gut immer oft eher etwas finde fand gibt gab einfach
""".split())


def auswertung(karten, top: int = 20) -> dict:
    """Einfache Auswertung über Objekte mit .text/.anzahl/.farbe (FeedbackKarte):
    häufigste Begriffe (ohne Füllwörter), mehrfach genannte Karten (gleicher
    Text oder oncoo-Häufigkeit > 1) und Nennungen je Farbe. Die oncoo-
    Häufigkeit zählt als Gewicht ("+"-Klick = weitere Nennung)."""
    woerter = Counter()
    gleich = Counter()
    je_farbe = Counter()
    for k in karten:
        n = k.anzahl or 1
        for w in re.findall(r"[a-zA-ZäöüÄÖÜß][\wäöüÄÖÜß\-]+", k.text.lower()):
            if len(w) > 2 and w not in _STOPPWOERTER:
                woerter[w] += n
        gleich[" ".join(k.text.lower().split())] += n
        je_farbe[k.farbe] += n
    return {
        "anzahl": len(karten),
        "nennungen": sum(gleich.values()),
        "woerter": woerter.most_common(top),
        "mehrfach": [(t, n) for t, n in gleich.most_common() if n > 1],
        "max_wort": max(woerter.values()) if woerter else 0,
        "farben": [(FARBEN.get(f, "ohne Farbe"), f, n) for f, n in je_farbe.most_common()] if any(je_farbe) else [],
    }
