"""Passive text projection from an already verified managed reading file."""
from html.parser import HTMLParser
import re

PARAGRAPH_ID = re.compile(r"original-([1-9][0-9]{0,4})")


class _Projection(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = None
        self.active = None
        self.text = []
        self.blocks = []
        self.block = None
        self.ordinal = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = set((a.get("class") or "").split())
        if tag == "h1" and a.get("id") == "document-title":
            self._capture(tag,"title")
        elif tag == "div" and ("cluster" in classes or "annotation" in classes):
            if self.block is not None:
                raise ValueError("nested reading block")
            self.block = {"kind":"review" if "review" in classes else "note" if "note" in classes else "speech",
                          "paragraphs":[]}
        elif self.block is not None:
            if tag == "p" and "utterance" in classes:
                ordinal = PARAGRAPH_ID.fullmatch(a.get("id",""))
                if ordinal is None or int(ordinal[1]) != self.ordinal + 1:
                    raise ValueError("unexpected reading paragraph order")
                self.ordinal += 1
                self._capture(tag,"paragraph")
            elif "annotation-title" in classes and tag in {"p","strong"}:
                self._capture(tag,"name" if self.block["kind"]=="speech" else "label")
            elif tag == "time":
                self._capture(tag,"time")

    def _capture(self,tag,kind):
        if self.active is not None:
            raise ValueError("nested reading text fields")
        self.active = (tag,kind)
        self.text = []

    def handle_data(self,data):
        if self.active is not None:
            self.text.append(data)

    def handle_endtag(self,tag):
        if self.active is not None and tag == self.active[0]:
            value = "".join(self.text)
            kind = self.active[1]
            self.active = None
            if kind=="title":
                if self.title is not None:
                    raise ValueError("duplicate reading title")
                self.title=value
            elif kind=="paragraph":
                self.block["paragraphs"].append({"ordinal":self.ordinal,"text":value})
            else:
                self.block[kind]=value
        if tag == "div" and self.block is not None:
            if self.active is not None or not self.block["paragraphs"]:
                raise ValueError("incomplete reading block")
            self.blocks.append(self.block)
            self.block=None


def verified_named_text(content, count):
    """The caller has already checked file identity and the immutable digest."""
    parser = _Projection()
    parser.feed(content.decode("utf-8"))
    parser.close()
    if not parser.title or parser.active is not None or parser.block is not None or parser.ordinal != count:
        raise ValueError("unexpected managed reading structure")
    return {"title":parser.title,"blocks":parser.blocks}
