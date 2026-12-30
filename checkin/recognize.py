"""Local-only bitmap comparison against fixed digit/capital masks. No network calls."""
from io import BytesIO

# Misc Fixed Bold. Original BDF copyright Libor Skarvada (libor@informatics.muni.cz).
# The following row masks are derived from libgd/src/gdfontg.c.
MASKS = {
    "0": bytes.fromhex("183c66c3c3c3c3663c18"),
    "1": bytes.fromhex("1838781818181818187e"),
    "2": bytes.fromhex("3c66c303060c183060ff"),
    "3": bytes.fromhex("7cc603061c060303c67c"),
    "4": bytes.fromhex("060e1e3666c6ff060606"),
    "5": bytes.fromhex("fec0c0dce60303c3663c"),
    "6": bytes.fromhex("3c66c2c0dce6c3c3663c"),
    "7": bytes.fromhex("ff0303060c183060c0c0"),
    "8": bytes.fromhex("3c66c3663c66c3c3663c"),
    "9": bytes.fromhex("3c66c3c3673b0343663c"),
    "A": bytes.fromhex("183c66c3c3c3ffc3c3c3"),
    "B": bytes.fromhex("fcc6c3c6fcc6c3c3c6fc"),
    "C": bytes.fromhex("3e63c1c0c0c0c0c1633e"),
    "D": bytes.fromhex("fcc6c3c3c3c3c3c3c6fc"),
    "E": bytes.fromhex("fec0c0c0fcc0c0c0c0fe"),
    "F": bytes.fromhex("ffc0c0c0fcc0c0c0c0c0"),
    "G": bytes.fromhex("3e63c0c0c0c7c3c3633e"),
    "H": bytes.fromhex("c3c3c3c3ffc3c3c3c3c3"),
    "I": bytes.fromhex("7e18181818181818187e"),
    "J": bytes.fromhex("1e060606060606466c38"),
    "K": bytes.fromhex("c3c6ccd8f0f0d8ccc6c3"),
    "L": bytes.fromhex("c0c0c0c0c0c0c0c0c0fe"),
    "M": bytes.fromhex("c3e7ffdbdbdbc3c3c3c3"),
    "N": bytes.fromhex("c3e3f3f3dbdbcfc7c7c3"),
    "O": bytes.fromhex("3c66c3c3c3c3c3c3663c"),
    "P": bytes.fromhex("fec3c3c3fec0c0c0c0c0"),
    "Q": bytes.fromhex("3c66c3c3c3c3dbcf663d"),
    "R": bytes.fromhex("fec3c3c3fef8ccc6c3c3"),
    "S": bytes.fromhex("7ec3c0c07e030303c37e"),
    "T": bytes.fromhex("ff181818181818181818"),
    "U": bytes.fromhex("c3c3c3c3c3c3c3c3663c"),
    "V": bytes.fromhex("c3c3c36666663c3c1818"),
    "W": bytes.fromhex("c3c3c3c3dbdbdbffe7c3"),
    "X": bytes.fromhex("c3c3663c18183c66c3c3"),
    "Y": bytes.fromhex("c3c3663c181818181818"),
    "Z": bytes.fromhex("fe06060c183060c0c0fe"),
}
GLYPHS = {key: {(x,y) for y,row in enumerate(rows) for x in range(8) if row & (128>>x)}
          for key,rows in MASKS.items()}


def recognize(data):
    from PIL import Image
    with Image.open(BytesIO(data),formats=['PNG','JPEG','GIF']) as img:
        if img.size != (150,40) or getattr(img,"is_animated",False):
            return None
        pix=img.convert('RGB').load()

    def decode(threshold):
        text=''
        for left in range(24,115,18):
            ink={(x-left,y-15) for y in range(12,28) for x in range(left-3,left+11)
                 if max(pix[x,y])<threshold}
            if not 12<=len(ink)<=70:
                return None
            scores={k:100 for k in GLYPHS}
            for dx in range(-2,3):
                for dy in range(-2,3):
                    points={(x-dx,y-dy) for x,y in ink}
                    for k,glyph in GLYPHS.items():
                        scores[k]=min(scores[k],len(glyph^points))
            first,second=sorted(scores,key=scores.get)[:2]
            if scores[first]>5 or scores[second]-scores[first]<3:
                return None
            text+=first
        return text
    value=decode(75)
    return value if value and value==decode(110) else None
