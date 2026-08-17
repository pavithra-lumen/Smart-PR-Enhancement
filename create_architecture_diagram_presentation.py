from datetime import datetime
from pathlib import Path

from pptx import Presentation
from pptx.util import Inches

from create_tool_overview_presentation import add_architecture_diagram


OUTPUT_PATH = Path(__file__).resolve().parent / "github-pr-copilot-helper-architecture-diagram.pptx"


def save_presentation(presentation):
    try:
        presentation.save(str(OUTPUT_PATH))
        return OUTPUT_PATH
    except PermissionError:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        fallback_path = OUTPUT_PATH.with_stem(f"{OUTPUT_PATH.stem}-{timestamp}")
        presentation.save(str(fallback_path))
        return fallback_path


def build_presentation():
    presentation = Presentation()
    presentation.slide_width = Inches(13.33)
    presentation.slide_height = Inches(7.5)
    blank = presentation.slide_layouts[6]

    slide = presentation.slides.add_slide(blank)
    add_architecture_diagram(slide)

    return save_presentation(presentation)


if __name__ == "__main__":
    final_path = build_presentation()
    print(final_path)