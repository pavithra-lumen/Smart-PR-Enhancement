from datetime import datetime
from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_AUTO_SHAPE_TYPE
from pptx.util import Inches, Pt


OUTPUT_PATH = Path(__file__).resolve().parent / "github-pr-copilot-helper-tool-overview.pptx"

TITLE_COLOR = RGBColor(15, 23, 42)
ACCENT_COLOR = RGBColor(14, 116, 144)
TEXT_COLOR = RGBColor(51, 65, 85)
BG_COLOR = RGBColor(248, 250, 252)
SUBTLE_COLOR = RGBColor(71, 85, 105)
CARD_BORDER = RGBColor(148, 163, 184)
INPUT_COLOR = RGBColor(224, 242, 254)
PROCESS_COLOR = RGBColor(220, 252, 231)
AI_COLOR = RGBColor(254, 249, 195)
OUTPUT_COLOR = RGBColor(254, 226, 226)
LAYER_COLOR = RGBColor(241, 245, 249)


def add_background(slide):
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = BG_COLOR

    band = slide.shapes.add_shape(
        MSO_AUTO_SHAPE_TYPE.RECTANGLE,
        Inches(0),
        Inches(0),
        Inches(13.33),
        Inches(0.45),
    )
    band.fill.solid()
    band.fill.fore_color.rgb = ACCENT_COLOR
    band.line.fill.background()


def style_title(shape):
    paragraph = shape.text_frame.paragraphs[0]
    paragraph.font.name = "Aptos Display"
    paragraph.font.size = Pt(26)
    paragraph.font.bold = True
    paragraph.font.color.rgb = TITLE_COLOR


def style_subtitle(shape):
    paragraph = shape.text_frame.paragraphs[0]
    paragraph.font.name = "Aptos"
    paragraph.font.size = Pt(14)
    paragraph.font.color.rgb = SUBTLE_COLOR


def style_body(shape):
    text_frame = shape.text_frame
    text_frame.word_wrap = True
    for paragraph in text_frame.paragraphs:
        for run in paragraph.runs:
            run.font.name = "Aptos"
            run.font.size = Pt(18)
            run.font.color.rgb = TEXT_COLOR


def add_bullets(slide, title, bullets, subtitle=""):
    add_background(slide)
    title_box = slide.shapes.add_textbox(Inches(0.75), Inches(0.85), Inches(11.75), Inches(0.7))
    title_box.text = title
    style_title(title_box)

    if subtitle:
        subtitle_box = slide.shapes.add_textbox(Inches(0.78), Inches(1.48), Inches(11.5), Inches(0.35))
        subtitle_box.text = subtitle
        style_subtitle(subtitle_box)

    body = slide.shapes.add_textbox(Inches(1.0), Inches(1.95), Inches(11.2), Inches(4.9))
    text_frame = body.text_frame
    text_frame.clear()

    first = True
    for bullet in bullets:
        paragraph = text_frame.paragraphs[0] if first else text_frame.add_paragraph()
        paragraph.text = bullet
        paragraph.space_after = Pt(12)
        first = False

    style_body(body)


def add_box(slide, left, top, width, height, title, lines, fill_color):
    shape = slide.shapes.add_shape(
        MSO_AUTO_SHAPE_TYPE.ROUNDED_RECTANGLE,
        Inches(left),
        Inches(top),
        Inches(width),
        Inches(height),
    )
    shape.fill.solid()
    shape.fill.fore_color.rgb = fill_color
    shape.line.color.rgb = CARD_BORDER

    text_frame = shape.text_frame
    text_frame.clear()
    text_frame.word_wrap = True

    title_paragraph = text_frame.paragraphs[0]
    title_paragraph.text = title
    title_paragraph.space_after = Pt(6)
    for run in title_paragraph.runs:
        run.font.name = "Aptos Display"
        run.font.size = Pt(15)
        run.font.bold = True
        run.font.color.rgb = TITLE_COLOR

    for line in lines:
        paragraph = text_frame.add_paragraph()
        paragraph.text = line
        paragraph.space_after = Pt(4)

    for paragraph in text_frame.paragraphs[1:]:
        for run in paragraph.runs:
            run.font.name = "Aptos"
            run.font.size = Pt(11)
            run.font.color.rgb = TEXT_COLOR


def add_arrow(slide, left, top, width=0.6, height=0.28):
    shape = slide.shapes.add_shape(
        MSO_AUTO_SHAPE_TYPE.CHEVRON,
        Inches(left),
        Inches(top),
        Inches(width),
        Inches(height),
    )
    shape.fill.solid()
    shape.fill.fore_color.rgb = ACCENT_COLOR
    shape.line.fill.background()


def add_lane_label(slide, left, top, width, height, text):
    shape = slide.shapes.add_shape(
        MSO_AUTO_SHAPE_TYPE.ROUNDED_RECTANGLE,
        Inches(left),
        Inches(top),
        Inches(width),
        Inches(height),
    )
    shape.fill.solid()
    shape.fill.fore_color.rgb = LAYER_COLOR
    shape.line.color.rgb = CARD_BORDER
    text_frame = shape.text_frame
    text_frame.clear()
    paragraph = text_frame.paragraphs[0]
    paragraph.text = text
    for run in paragraph.runs:
        run.font.name = "Aptos Display"
        run.font.size = Pt(12)
        run.font.bold = True
        run.font.color.rgb = SUBTLE_COLOR


def add_connector_label(slide, left, top, text):
    box = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(0.85), Inches(0.22))
    text_frame = box.text_frame
    text_frame.clear()
    paragraph = text_frame.paragraphs[0]
    paragraph.text = text
    for run in paragraph.runs:
        run.font.name = "Aptos"
        run.font.size = Pt(8)
        run.font.color.rgb = SUBTLE_COLOR


def add_caption(slide, left, top, width, text):
    box = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(0.45))
    text_frame = box.text_frame
    text_frame.clear()
    text_frame.word_wrap = True
    paragraph = text_frame.paragraphs[0]
    paragraph.text = text
    for run in paragraph.runs:
        run.font.name = "Aptos"
        run.font.size = Pt(9)
        run.font.color.rgb = SUBTLE_COLOR


def add_architecture_diagram(slide):
    add_background(slide)

    title_box = slide.shapes.add_textbox(Inches(0.75), Inches(0.85), Inches(11.75), Inches(0.7))
    title_box.text = "Architecture Diagram"
    style_title(title_box)

    subtitle_box = slide.shapes.add_textbox(Inches(0.78), Inches(1.48), Inches(11.5), Inches(0.35))
    subtitle_box.text = "Layered execution view showing data ingress, orchestration, inference, control-plane policy enforcement, and persistence/notification outputs."
    style_subtitle(subtitle_box)

    add_lane_label(slide, 0.72, 1.98, 1.25, 0.35, "Data Plane")
    add_lane_label(slide, 0.72, 4.38, 1.55, 0.35, "Control Plane")

    add_box(slide, 0.7, 2.45, 2.0, 1.7, "Ingress Adapters", [
        "GitHub PR / review APIs",
        "Diff, comment, and check-run fetch",
        "Optional Jenkins console ingestion",
    ], INPUT_COLOR)
    add_caption(slide, 0.78, 4.2, 1.85, "Collects raw pull-request context, review artifacts, and CI telemetry from upstream systems.")
    add_arrow(slide, 2.82, 3.1)
    add_connector_label(slide, 2.86, 2.8, "events")
    add_box(slide, 3.45, 2.45, 2.15, 1.7, "Normalization Layer", [
        "Dataclass projection",
        "Comment canonicalization",
        "Duplicate / conflict heuristics",
    ], PROCESS_COLOR)
    add_caption(slide, 3.53, 4.2, 2.0, "Transforms heterogeneous API responses into stable internal records used for analysis, prioritization, and report assembly.")
    add_arrow(slide, 5.72, 3.1)
    add_connector_label(slide, 5.77, 2.8, "prompt ctx")
    add_box(slide, 6.35, 2.45, 2.1, 1.7, "Inference Orchestrator", [
        "Azure OpenAI prompt assembly",
        "Resolution-plan synthesis",
        "Reply / fix recommendation output",
    ], AI_COLOR)
    add_caption(slide, 6.43, 4.2, 1.95, "Builds bounded prompts from PR context and converts model responses into structured remediation guidance.")
    add_arrow(slide, 8.58, 3.1)
    add_connector_label(slide, 8.61, 2.8, "actions")
    add_box(slide, 9.2, 2.45, 3.0, 1.7, "Output and Persistence", [
        "Markdown report generation",
        "PR reply / thread resolution",
        "Audit log, rollback, notifications",
    ], OUTPUT_COLOR)
    add_caption(slide, 9.3, 4.2, 2.8, "Materializes operator-facing reports and, when enabled, executes controlled write actions with audit and recovery support.")

    add_box(slide, 1.0, 4.85, 2.7, 1.3, "Execution Runtimes", [
        "CLI entrypoint",
        "PowerShell operator wrapper",
        "Viewer and monitor runtimes",
    ], RGBColor(237, 233, 254))
    add_caption(slide, 1.08, 6.17, 2.55, "Hosts the same orchestration logic across manual, interactive, and event-driven execution patterns.")
    add_box(slide, 4.15, 4.85, 2.95, 1.3, "Policy and Guardrails", [
        "Approval-gated remote writes",
        "Scoped automation mode",
        "Validation and revert checkpoints",
    ], RGBColor(254, 243, 199))
    add_caption(slide, 4.24, 6.17, 2.8, "Constrains automation scope so AI suggestions remain subject to operator approval, validation, and rollback rules.")
    add_box(slide, 7.55, 4.85, 2.95, 1.3, "External Services", [
        "GitHub REST / webhook surfaces",
        "Teams, SMTP, Azure Table Storage",
        "Jenkins CI telemetry endpoints",
    ], RGBColor(226, 232, 240))
    add_caption(slide, 7.64, 6.17, 2.78, "Provides surrounding enterprise integration points for collaboration, persistence, notifications, and CI signal retrieval.")

    add_arrow(slide, 3.25, 5.3, 0.5, 0.22)
    add_arrow(slide, 7.05, 5.3, 0.5, 0.22)
    add_connector_label(slide, 3.23, 5.05, "policy")
    add_connector_label(slide, 7.02, 5.05, "I/O")

    add_caption(slide, 10.8, 5.02, 1.8, "Write-path actions stay bounded by confirmation, policy mode, and rollback metadata.")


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

    slides = [
        (
            "GitHub PR Copilot Helper",
            [
                "A Python-based PR review orchestration utility for analyzing and resolving GitHub pull request feedback.",
                "It correlates diff context, reviewer comments, CI signals, and LLM-generated recommendations into a single decision workflow.",
                "The primary objective is to reduce manual triage latency while preserving explicit human approval boundaries for write actions.",
            ],
            "Technical overview of the review-analysis and resolution pipeline.",
        ),
        (
            "What The Tool Does",
            [
                "Ingests PR file diffs, inline review comments, issue comments, and check-run metadata from GitHub APIs.",
                "Executes comment normalization, topical classification, duplicate/conflict detection, and heuristic risk stratification across the PR review surface.",
                "Builds a structured remediation artifact containing suggested code changes, reply drafts, validation commands, and unresolved exception paths.",
                "Can optionally execute bounded remote mutations such as posting replies, resolving review threads, and coordinating controlled PR-branch code-fix flows.",
            ],
            "Transforms distributed review feedback into an actionable, auditable remediation plan.",
        ),
        (
            "Why Teams Use It",
            [
                "Reduces review-cycle overhead by collapsing disparate comment streams, CI telemetry, and remediation proposals into a single operator-facing artifact.",
                "Standardizes PR remediation handling through a deterministic classification, prioritization, and response-synthesis pipeline.",
                "Constrains operational risk with approval-gated execution, bounded automation scopes, and rollbackable action batches.",
                "Improves observability and governance with audit logs, validation evidence, state persistence, and reproducible markdown outputs.",
            ],
            "Primary value: lower triage latency with stronger consistency and control-plane visibility.",
        ),
        (
            "Architecture Diagram",
            [],
            "",
        ),
        (
            "Key Capabilities",
            [
                "PR diff inspection, impacted-module identification, and contextual code-surface analysis.",
                "Copilot-authored and human-authored review comment ingestion with normalized internal record projection.",
                "LLM-assisted remediation guidance, reply drafting, and fix recommendation synthesis under explicit policy constraints.",
                "Optional notification, validation, resolution, rollback, and stateful monitoring workflows with persisted audit metadata.",
            ],
            "Supports both report-only execution and bounded action-oriented remediation flows.",
        ),
        (
            "Operating Modes",
            [
                "CLI mode for deterministic PR analysis, artifact generation, and controlled action invocation.",
                "PowerShell wrapper for operator-friendly interactive execution in Windows-based engineering environments.",
                "Local viewer for report navigation, PR-side action triggering, and lower-latency review operations.",
                "Monitor and Azure Function runtimes for polling-based or webhook-driven event processing and notification dispatch.",
            ],
            "The runtime model supports both local developer workflows and semi-automated operational deployment patterns.",
        ),
        (
            "AI and Safety Controls",
            [
                "Uses Azure OpenAI in inference-only mode to synthesize remediation plans, reviewer-facing replies, and bounded fix guidance.",
                "Requires explicit operator confirmation before higher-impact remote actions, branch mutations, or broad auto-resolution flows.",
                "Applies a minimal-change decision policy and degrades to manual follow-up when repository context or confidence signals are insufficient.",
                "Persists audit records, action-batch metadata, rollback material, and monitor state for accountability and recovery handling.",
            ],
            "LLM assistance is wrapped in policy controls rather than treated as an autonomous source of truth.",
        ),
        (
            "Summary",
            [
                "GitHub PR Copilot Helper functions as a lightweight orchestration layer for PR review remediation.",
                "It improves turnaround time, process consistency, and operational visibility without displacing engineering judgment.",
                "Its core strength is the combination of LLM-assisted reasoning, deterministic workflow controls, and traceable execution artifacts.",
            ],
            "Recommended message: controlled AI-assisted PR remediation with auditable execution paths.",
        ),
    ]

    for title, bullets, subtitle in slides:
        slide = presentation.slides.add_slide(blank)
        if title == "Architecture Diagram":
            add_architecture_diagram(slide)
        else:
            add_bullets(slide, title, bullets, subtitle)

    return save_presentation(presentation)


if __name__ == "__main__":
    final_path = build_presentation()
    print(final_path)