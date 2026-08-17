from pathlib import Path
from datetime import datetime

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_AUTO_SHAPE_TYPE
from pptx.util import Inches, Pt


OUTPUT_PATH = Path(__file__).resolve().parent / "github-pr-copilot-helper-technical-overview.pptx"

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


def style_body(shape):
    text_frame = shape.text_frame
    text_frame.word_wrap = True
    for paragraph in text_frame.paragraphs:
        for run in paragraph.runs:
            run.font.name = "Aptos"
            run.font.size = Pt(18)
            run.font.color.rgb = TEXT_COLOR


def style_subtitle(shape):
    paragraph = shape.text_frame.paragraphs[0]
    paragraph.font.name = "Aptos"
    paragraph.font.size = Pt(14)
    paragraph.font.color.rgb = SUBTLE_COLOR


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
        run.font.size = Pt(16)
        run.font.bold = True
        run.font.color.rgb = TITLE_COLOR

    for line in lines:
        paragraph = text_frame.add_paragraph()
        paragraph.text = line
        paragraph.level = 0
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


def add_architecture_diagram(slide):
    add_background(slide)
    title_box = slide.shapes.add_textbox(Inches(0.75), Inches(0.85), Inches(11.75), Inches(0.7))
    title_box.text = "Architecture Diagram"
    style_title(title_box)

    subtitle_box = slide.shapes.add_textbox(Inches(0.78), Inches(1.48), Inches(11.5), Inches(0.35))
    subtitle_box.text = "End-to-end flow from PR event intake through AI-assisted analysis, governance controls, and output channels."
    style_subtitle(subtitle_box)

    add_box(
        slide, 0.7, 2.0, 2.1, 2.0,
        "Inputs",
        [
            "GitHub PR metadata",
            "Review comments",
            "Issue comments",
            "CI/Jenkins status",
        ],
        INPUT_COLOR,
    )
    add_arrow(slide, 2.95, 2.8)
    add_box(
        slide, 3.5, 2.0, 2.4, 2.0,
        "Resolver Core",
        [
            "Normalize comments",
            "Classify and de-duplicate",
            "Build diff context",
            "Generate report sections",
        ],
        PROCESS_COLOR,
    )
    add_arrow(slide, 6.05, 2.8)
    add_box(
        slide, 6.6, 2.0, 2.3, 2.0,
        "AI Services",
        [
            "Azure OpenAI inference",
            "Prompt from PR context",
            "Suggested replies/fixes",
        ],
        AI_COLOR,
    )
    add_arrow(slide, 9.05, 2.8)
    add_box(
        slide, 9.6, 2.0, 2.9, 2.0,
        "Outputs",
        [
            "Markdown resolution report",
            "Optional PR replies/resolution",
            "Teams/Outlook notifications",
            "Azure Table + audit logs",
        ],
        OUTPUT_COLOR,
    )

    add_box(
        slide, 1.4, 4.45, 3.1, 1.45,
        "Execution Modes",
        [
            "CLI resolver",
            "Local web viewer",
            "Monitor mode",
            "Azure Function webhook",
        ],
        RGBColor(237, 233, 254),
    )
    add_box(
        slide, 5.1, 4.45, 3.2, 1.45,
        "Safety Controls",
        [
            "Approval prompts",
            "Safe-mode policies",
            "Rollback support",
            "State persistence",
        ],
        RGBColor(254, 243, 199),
    )
    add_box(
        slide, 8.9, 4.45, 2.4, 1.45,
        "External Services",
        [
            "GitHub APIs",
            "Jenkins",
            "Teams",
            "SMTP",
        ],
        RGBColor(226, 232, 240),
    )


def save_presentation(presentation):
    try:
        presentation.save(str(OUTPUT_PATH))
        return OUTPUT_PATH
    except PermissionError:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        fallback_path = OUTPUT_PATH.with_stem(f"{OUTPUT_PATH.stem}-{timestamp}")
        presentation.save(str(fallback_path))
        return fallback_path


def add_bullets(slide, title, bullets, subtitle=""):
    add_background(slide)
    title_box = slide.shapes.add_textbox(Inches(0.75), Inches(0.85), Inches(11.75), Inches(0.7))
    title_box.text = title
    style_title(title_box)

    if subtitle:
        subtitle_box = slide.shapes.add_textbox(Inches(0.78), Inches(1.48), Inches(11.5), Inches(0.35))
        subtitle_box.text = subtitle
        style_subtitle(subtitle_box)

    body = slide.shapes.add_textbox(Inches(1.0), Inches(1.95), Inches(11.2), Inches(4.85))
    text_frame = body.text_frame
    text_frame.clear()

    first = True
    for bullet in bullets:
        paragraph = text_frame.paragraphs[0] if first else text_frame.add_paragraph()
        paragraph.text = bullet
        paragraph.level = 0
        paragraph.space_after = Pt(12)
        first = False

    style_body(body)


def build_presentation():
    presentation = Presentation()
    presentation.slide_width = Inches(13.33)
    presentation.slide_height = Inches(7.5)

    blank = presentation.slide_layouts[6]

    slides = [
        (
            "Project Overview",
            [
                "GitHub PR Copilot Helper is a Python-based assistant that improves pull-request review workflows.",
                "It combines GitHub discussion context, CI signals, and AI-assisted analysis to produce clear next actions for reviewers and authors.",
                "The project is designed for analysis-first operation, with controlled automation for teams that want faster review cycles without losing governance.",
                "Main operating modes are CLI execution, interactive viewer workflow, monitor mode, and optional Azure Function webhook integration.",
            ],
            "Technical overview deck focused on architecture, data, model governance, and compliance readiness.",
        ),
        (
            "Problem It Solves",
            [
                "PR feedback is often fragmented across review comments, issue comments, and CI systems, making resolution slow and inconsistent.",
                "Teams struggle to prioritize comments, detect duplicates or conflicts, and decide what can be safely auto-resolved.",
                "Manual triage and follow-up increase cycle time, especially in repositories with high PR volume.",
                "This tool centralizes review context into one structured flow so teams can move from comment collection to validated resolution faster.",
            ],
            "Target outcome: reduce review friction while preserving human oversight for high-impact decisions.",
        ),
        (
            "What the Tool Does",
            [
                "Pulls PR metadata, code-review comments, issue comments, and check-run status from GitHub APIs.",
                "Normalizes and classifies comments, flags duplicates/conflicts, and builds risk-aware remediation guidance.",
                "Generates a markdown resolution report with recommended actions, reply drafts, unresolved items, and validation checkpoints.",
                "Optionally performs controlled remote actions (comment replies and thread resolution) only under configured policy and approval gates.",
            ],
            "In simple terms: it turns scattered PR feedback into a prioritized, auditable resolution workflow.",
        ),
        (
            "Project Benefits",
            [
                "Faster pull-request turnaround by reducing time spent on repetitive triage and manual summarization.",
                "Higher review consistency through standardized categorization and recommendation patterns.",
                "Better risk control with safe-mode, explicit confirmations, rollback support, and full audit trails.",
                "Stronger engineering governance with traceable AI-assisted actions and repeatable validation checkpoints.",
            ],
            "Business impact: improved engineering throughput with lower process risk.",
        ),
        (
            "How Useful to Team",
            [
                "Developers get clearer, consolidated action lists so they can close PR comments with less context switching.",
                "Reviewers gain better visibility into unresolved risk areas, duplicate feedback, and confidence-rated suggestions.",
                "Tech leads and release owners receive more predictable review quality and a measurable audit trail for governance.",
                "Operations and compliance stakeholders can inspect logs, approval points, and rollback evidence for accountability.",
            ],
            "Utility by role: contributor, reviewer, lead, and governance teams all benefit from the same shared workflow artifacts.",
        ),
        (
            "Technical Architecture",
            [
                "Entry points: Python CLI script, PowerShell launcher, local viewer UI, and Azure Function webhook handler.",
                "Integration layer: GitHub REST APIs, optional Jenkins parsing, Teams webhook notifications, SMTP reminders, and Azure Table Storage.",
                "Processing layer: comment normalization, categorization, duplicate/conflict detection, CI failure extraction, and report generation.",
                "Control layer: approval prompts, safe-mode policies, rollback support, monitor state persistence, and audit JSONL logging.",
            ],
            "Architecture pattern: API-driven ingestion, deterministic preprocessing, model-assisted recommendation, policy-gated execution.",
        ),
        (
            "Models: Model Description, Model Deployment, Responsible AI",
            [
                "Model description: Azure OpenAI chat model is used for inference-only generation of review guidance and draft responses.",
                "Model deployment: runtime uses Azure OpenAI endpoint/deployment/key configuration (for example AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_DEPLOYMENT).",
                "Model operating boundary: no model training or fine-tuning in this repository; prompts are built from current PR context at runtime.",
                "Responsible AI controls: human-in-the-loop approval, minimal-change preference, confidence/risk-aware recommendations, and auditable action records.",
            ],
            "Responsible use principle: assist reviewers, do not replace accountable engineering judgment.",
        ),
        (
            "Datasets: Data Attributes, Data Owners, Data Custodians",
            [
                "Data attributes include PR number, comment IDs, author/login, file path, line context, timestamp, check-run status, and action history.",
                "Runtime datasets are operational: GitHub PR/review data, optional Jenkins logs, generated markdown reports, and audit/state records.",
                "Data owner recommendation: assign engineering manager or repository service owner as accountable business owner for PR workflow data.",
                "Data custodian recommendation: assign platform/repo-admin operations role for retention, access control, backup, and deletion workflow execution.",
            ],
            "Current status: owner/custodian roles should be formally recorded in project governance documents before production sign-off.",
        ),
        (
            "Agent Use: Autonomous AI Behavior",
            [
                "Yes. The project includes agent-like behavior that can monitor PR events and execute configured response workflows.",
                "Autonomous scope is constrained to repository review operations, not open-ended system actions.",
                "Boundaries include policy mode selection, confirmation prompts, comment-scoped controls, and rollback capability.",
                "Recommendation: define approved autonomy level by environment (dev/stage/prod) and document permitted action types.",
            ],
            "Governed autonomy: practical automation with explicit guardrails and accountability.",
        ),
        (
            "Open-Source Libraries and IPs",
            [
                "Runtime open-source dependencies include azure-functions and azure-data-tables in the Azure Function path.",
                "Core implementation also relies heavily on Python standard library modules, minimizing dependency surface area.",
                "Presentation generation uses python-pptx as a documentation-time dependency.",
                "IP controls should cover source ownership, third-party license obligations, and retention policy for generated AI text artifacts.",
            ],
            "Action item: keep an up-to-date SBOM/dependency inventory aligned with deployment packaging.",
        ),
        (
            "Compliance and Regulatory Requirements",
            [
                "Privacy and security controls should enforce least-privilege access, secret management, and logging with redaction where required.",
                "Data lifecycle requirements should define classification, retention period, deletion process, and legal basis for processing review content.",
                "AI governance requirements should include human approval rules, explainability expectations, and rollback/incident response procedures.",
                "Regulatory readiness should be validated against internal policy baselines and any applicable jurisdictional obligations before production rollout.",
            ],
            "Compliance posture: technically prepared for controlled use, pending formal governance ownership and evidence completion.",
        ),
    ]

    for title, bullets, subtitle in slides:
        slide = presentation.slides.add_slide(blank)
        add_bullets(slide, title, bullets, subtitle)

        if title == "Technical Architecture":
            diagram_slide = presentation.slides.add_slide(blank)
            add_architecture_diagram(diagram_slide)

    return save_presentation(presentation)


if __name__ == "__main__":
    final_path = build_presentation()
    print(final_path)