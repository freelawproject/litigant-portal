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


def _caption(top):
    # The Answer and Counterclaims prints a two-line title beside the
    # caption, which pushes the caption 14 points lower than the Answer's.
    return [
        _text("plaintiff_landlord", 73, top, 180),
        _text("case_number", 374, top, 126),
        _text("judge", 355, top - 42, 144),
        _text("defendant_tenants", 73, top - 83, 180),
    ]


# The Answer's reasons for denying the amount owed. Both forms print them in
# the same words at the same positions: the last one, "other reasons", tops
# the second page.
DEFENSES = [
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
]

OTHER_REASONS = [
    _check("defense_other", 72, 743),
    _text("other_reasons_first_line", 273, 743, 264),
    _area("other_reasons", 73, 664, 468, 68),
]


def _proof_of_service(checks):
    """The two mailing blocks, laid out the same on both forms below the
    "If the Landlord has an attorney" checkboxes at height ``checks``."""
    # The three address lines sit 13 points apart, so FormFyxer's boxes put
    # the underline through the text. Raised 2 points, a point shorter and a
    # point smaller so stacked lines don't touch.
    first, second, third = checks - 54, checks - 67, checks - 81
    return [
        _check("served_landlord_attorney", 73, checks, size=7),
        _check("served_landlord", 325, checks, size=7),
        _text("landlord_attorney_name", 75, checks - 28, 228),
        _text("landlord_attorney_address_line_1", 75, first, 228, 9, 11),
        _text("landlord_attorney_address_line_2", 75, second, 228, 9, 11),
        _text("landlord_attorney_address_line_3", 75, third, 228, 9, 11),
        _text("landlord_name", 327, checks - 28, 210),
        _text("landlord_address_line_1", 327, first, 210, 9, 11),
        _text("landlord_address_line_2", 327, second, 210, 9, 11),
        _text("landlord_address_line_3", 327, third, 210, 9, 11),
        _text("tenant_signature", 342, checks - 138, 126),
    ]


# Answer of Defendant(s), "Rev. December 2021", pages 10-11 of the Self
# Help Center's 14-page answer packet. Positions are FormFyxer's, in PDF
# points from the bottom-left corner.
ANSWER = [
    # Page 1: caption, then the defenses in the order printed.
    _caption(703) + DEFENSES,
    # Page 2: other reasons, signature block, proof of service.
    OTHER_REASONS
    + [
        _text("defendant_signature", 328, 554, 150),
        _text("defendant_name", 312, 512, 168),
        _text("defendant_address_line_1", 312, 485, 168),
        _text("defendant_address_line_2", 312, 457, 168),
        _text("defendant_phone", 312, 416, 168),
        _text("service_date", 218, 347, 114),
    ]
    + _proof_of_service(292),
]

# Answer and Counterclaims under 1923.061(b), "Rev. December 2021", pages
# 12-14 of the same packet: the Answer's text word for word, then five
# counterclaims, the total claimed, and the same signature block and proof
# of service. FormFyxer missed the checkboxes for counterclaims 3 and 5;
# those two sit beside the printed boxes, placed by eye.
ANSWER_COUNTERCLAIMS = [
    # Page 1: the same as the Answer's, below a lower caption.
    _caption(689) + DEFENSES,
    # Page 2: other reasons, then counterclaims 1 to 4.
    OTHER_REASONS
    + [
        _check("counterclaim_deposit", 90, 552),
        _text("counterclaim_deposit_amount", 351, 552, 66),
        _text("counterclaim_deposit_double_amount", 209, 510, 72),
        _check("counterclaim_repairs", 90, 476),
        # The short blank after "including:" stays empty; the description
        # goes on the two full lines below it.
        _text("counterclaim_repairs_first_line", 456, 475, 36),
        _area("counterclaim_repairs_description", 94, 424, 354, 33),
        _text("counterclaim_repairs_amount", 253, 403, 48),
        _check("counterclaim_conditions", 90, 338),
        # Four numbered lines 14 points apart; raised and shrunk like the
        # proof-of-service address lines.
        _text("counterclaim_condition_1", 86, 227, 330, 9, 11),
        _text("counterclaim_condition_2", 89, 213, 330, 9, 11),
        _text("counterclaim_condition_3", 92, 199, 330, 9, 11),
        _text("counterclaim_condition_4", 92, 185, 330, 9, 11),
        _check("counterclaim_rent_difference", 90, 146),
        _text("counterclaim_rent_difference_amount", 224, 146, 156),
    ],
    # Page 3: counterclaim 5, the total claimed, signature block, proof of
    # service.
    [
        _check("counterclaim_injury", 90, 720),
        _text("counterclaim_injury_first_line", 173, 669, 324),
        _area("counterclaim_injury_explanation", 109, 607, 384, 54),
        _text("counterclaim_total", 78, 544, 120),
        _text("defendant_signature", 387, 505, 126),
        _text("defendant_name", 367, 450, 168),
        _text("defendant_address_line_1", 367, 422, 168),
        _text("defendant_address_line_2", 363, 394, 174),
        _text("defendant_phone", 363, 353, 174),
        _text("service_date", 218, 284, 114),
    ]
    + _proof_of_service(215),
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
    "fc-eviction-answer-counterclaims": (
        "LL-T Answer and CC.pdf",
        ANSWER_COUNTERCLAIMS,
    ),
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
