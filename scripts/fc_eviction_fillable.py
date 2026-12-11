"""Build fillable copies of Franklin County's flat eviction forms (#610).

The Self Help Center's forms are flat PDFs: printed blanks, no AcroForm
fields. The packet needs fillable PDFs (#535), so this adds the fields.
FormFyxer's ``auto_add_fields`` found the blanks and checkboxes once; its
names come from nearby text and shift onto the wrong label, so the
positions it found are kept here under names read off the page. Rerun this
when the court revises a form, then re-check every field by eye.

FormFyxer is not a project dependency. Run it from its own environment:

    uv venv --python 3.12 ~/.venvs/formfyxer
    uv pip install --python ~/.venvs/formfyxer formfyxer \
        "opencv-python<5" "opencv-python-headless<5"
    ~/.venvs/formfyxer/bin/python scripts/fc_eviction_fillable.py

OpenCV 5 dropped ``groupRectangles``, which FormFyxer's checkbox detection
still calls, hence the pin.

The fillable PDFs land in ``docassemble/fc-eviction/`` (the interview's
copy) and ``litigant_portal/corpus/forms/`` (the corpus copy), and both are
committed. Nothing in the app runs this script.
"""

# FormFyxer lives in its own environment (above), so the project's type
# checker can't resolve it.
# pyright: reportMissingImports=false, reportMissingModuleSource=false

import shutil
from pathlib import Path

import pikepdf
from formfyxer.pdf_wrangling import FieldType, FormField, set_fields
from reportlab.lib.colors import black

REPO = Path(__file__).resolve().parents[1]
# The court's blank forms come from the partner delivery, kept out of git
# until the court confirms they are public. See
# pilot-sources/franklin-county-oh/SOURCE.md.
SOURCES = REPO / "pilot-sources/franklin-county-oh/_local/eviction-delivery"
INTERVIEW_DIR = REPO / "docassemble/fc-eviction"
CORPUS_FORMS = REPO / "litigant_portal/corpus/forms"

TEXT_HEIGHT = 12

# No border or fill: the printed blank already shows where to write, and the
# filled form goes to the court. ReportLab draws a border and FormFyxer a
# pink fill unless told not to.
PLAIN = {"borderWidth": 0, "fillColor": None}


def _text(name, x, y, width, font_size=10, height=TEXT_HEIGHT):
    return FormField(
        name,
        FieldType.TEXT,
        x,
        y,
        font_size=font_size,
        configs={
            **PLAIN,
            "width": width,
            "height": height,
            "fieldFlags": "doNotScroll",
        },
    )


def _area(name, x, y, width, height, font_size=10):
    return FormField(
        name,
        FieldType.AREA,
        x,
        y,
        font_size=font_size,
        configs={
            **PLAIN,
            "width": width,
            "height": height,
            "fieldFlags": "multiline",
        },
    )


def _check(name, x, y, size=6):
    # ReportLab sizes a checkbox with ``size``, not width and height.
    # FormFyxer defaults a checkbox to a magenta forced border, a pink fill
    # and a blue check, so every one of those is overridden: only a black
    # check mark draws, over the box the form already prints.
    return FormField(
        name,
        FieldType.CHECK_BOX,
        x,
        y,
        configs={
            **PLAIN,
            "size": size,
            "buttonStyle": "check",
            "borderColor": black,
            "textColor": black,
            "forceBorder": False,
        },
    )


# Answer of Defendant(s), "Rev. December 2021", pages 10-11 of the Self
# Help Center's 14-page answer packet. Positions are FormFyxer's, in PDF
# points from the bottom-left corner.
ANSWER = [
    # Page 1: caption, then the defenses in the order printed.
    [
        _text("plaintiff_landlord", 73, 703, 180),
        _text("case_number", 374, 703, 126),
        _text("judge", 355, 661, 144),
        _text("defendant_tenants", 73, 620, 180),
        _check("defense_paid_in_full", 72, 468),
        _check("defense_paid_in_part", 72, 440),
        _text("paid_in_part_amount", 68, 426, 84),
        _check("defense_repairs", 72, 397),
        _text("repairs_amount", 297, 370, 162),
        _check("defense_work_for_rent", 72, 327),
        _check("defense_deposit_not_credited", 72, 285),
        _text("deposit_not_credited_amount", 304, 285, 84),
        _check("defense_deposit_withheld", 72, 243),
        _text("deposit_withheld_amount", 373, 243, 66),
        _text("deposit_withheld_double_amount", 243, 215, 72),
        _check("defense_late_charges", 72, 171),
        _check("defense_no_damage", 72, 113),
    ],
    # Page 2: other reasons, signature block, proof of service.
    [
        _check("defense_other", 72, 743),
        _text("other_reasons_first_line", 273, 743, 264),
        _area("other_reasons", 73, 664, 468, 68),
        _text("defendant_signature", 328, 554, 150),
        _text("defendant_name", 312, 512, 168),
        _text("defendant_address_line_1", 312, 485, 168),
        _text("defendant_address_line_2", 312, 457, 168),
        _text("defendant_phone", 312, 416, 168),
        _text("service_date", 218, 347, 114),
        _check("served_landlord_attorney", 73, 292, size=7),
        _check("served_landlord", 325, 292, size=7),
        _text("landlord_attorney_name", 75, 264, 228),
        # The three address lines sit 13 points apart, so FormFyxer's
        # boxes put the underline through the text. Raised 2 points, a point
        # shorter and a point smaller so stacked lines don't touch.
        _text("landlord_attorney_address_line_1", 75, 238, 228, 9, 11),
        _text("landlord_attorney_address_line_2", 75, 225, 228, 9, 11),
        _text("landlord_attorney_address_line_3", 75, 211, 228, 9, 11),
        _text("landlord_name", 327, 264, 210),
        _text("landlord_address_line_1", 327, 238, 210, 9, 11),
        _text("landlord_address_line_2", 327, 225, 210, 9, 11),
        _text("landlord_address_line_3", 327, 211, 210, 9, 11),
        _text("tenant_signature", 342, 154, 126),
    ],
]

# Application to Deposit Rent with the Clerk, rev. 2/14/2014 (#1211). The
# blanks the clerk or a notary fills get no field: the escrow case number,
# the "sworn to" date, and the notary and deputy clerk lines. The mediation
# start time is circled by hand. FormFyxer's names shifted onto the next
# label here too (it called the rent amount ``due_on_the``).
RENT_ESCROW = [
    # Page 1: both parties, the rent, the tenant's signature.
    [
        _text("tenant_name", 37, 525, 228),
        _text("tenant_address_line_1", 37, 504, 228),
        _text("tenant_address_line_2", 37, 483, 228),
        _text("tenant_phone_area_code", 103, 463, 30),
        _text("tenant_phone", 137, 463, 132),
        _text("landlord_name", 325, 525, 228),
        _text("landlord_address_line_1", 325, 504, 228),
        _text("landlord_address_line_2", 325, 483, 228),
        _text("landlord_phone_area_code", 391, 463, 30),
        _text("landlord_phone", 428, 463, 126),
        _text("rent_amount", 272, 363, 44),
        _text("rent_due_day", 373, 363, 28),
        _text("deposit_month", 79, 351, 154),
        _text("tenant_signature", 37, 147, 222),
    ],
    # Page 2: the clerk's notice to the landlord, addressed to them.
    [
        _text("notice_landlord_name", 59, 575, 228),
        _text("notice_landlord_address_line_1", 37, 547, 252),
        _text("notice_landlord_address_line_2", 37, 520, 252),
    ],
]

FORMS = {
    # output slug: (source file, fields per page)
    "fc-eviction-answer": ("LL-T Answr.pdf", ANSWER),
    "fc-eviction-rent-escrow": ("Escrow App.pdf", RENT_ESCROW),
}


def strip_metadata(path):
    """Drop the document info and XMP metadata. The court's source files
    name staff accounts and desktop paths there, and set_fields carries
    them over. qpdf writes only reachable objects, so nothing orphaned is
    left behind."""
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        for key in list(pdf.docinfo.keys()):
            del pdf.docinfo[key]
        if "/Metadata" in pdf.Root:
            del pdf.Root.Metadata
        pdf.save(path)


def main():
    for slug, (source, fields) in FORMS.items():
        built = INTERVIEW_DIR / f"{slug.removeprefix('fc-eviction-')}.pdf"
        set_fields(SOURCES / source, built, fields, overwrite=True)
        strip_metadata(built)
        shutil.copyfile(built, CORPUS_FORMS / f"{slug}.pdf")
        print(f"{slug}: {sum(len(page) for page in fields)} fields → {built}")


if __name__ == "__main__":
    main()
