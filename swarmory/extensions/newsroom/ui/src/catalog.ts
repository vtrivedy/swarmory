import { defineCatalog } from "@json-render/core";
import { schema } from "@json-render/react";
import { z } from "zod";

const metricItemSchema = z.object({
  label: z.string(),
  value: z.union([z.string(), z.number()]),
  delta: z.string().optional(),
  detail: z.string().optional(),
  subtext: z.string().optional(),
  provenance: z.string().optional(),
  flag: z.string().optional(),
  status: z.string().optional(),
});

const metricStripProps = z.object({
  title: z.string().optional(),
  items: z.array(metricItemSchema).optional(),
  from_facts: z.boolean().optional(),
  fact_kinds: z.array(z.string()).optional(),
  beat: z.string().optional(),
});

const evidenceProps = z.object({
  title: z.string().optional(),
  path: z.string().optional(),
  commit: z.string().optional(),
  content: z.string().optional(),
  takeaway: z.string().optional(),
  note: z.string().optional(),
  max_lines: z.number().optional(),
  language: z.string().optional(),
});

const workstreamItemSchema = z.object({
  slug: z.string().optional(),
  title: z.string(),
  status: z.string().optional(),
  summary: z.string().optional(),
  metric: z.string().optional(),
  channel: z.string().optional(),
  tags: z.array(z.string()).optional(),
  paths: z.array(z.string()).optional(),
  rejected_tries: z.union([z.number(), z.string()]).optional(),
  rejected: z.union([z.number(), z.string(), z.array(z.string())]).optional(),
  attempts: z.union([z.number(), z.string()]).optional(),
  note: z.string().optional(),
});

const workstreamListProps = z.object({
  title: z.string().optional(),
  takeaway: z.string().optional(),
  items: z.array(workstreamItemSchema),
});

const barItemSchema = z.object({
  label: z.string(),
  value: z.number(),
  display: z.string().optional(),
  highlight: z.boolean().optional(),
  tone: z.string().optional(),
  note: z.string().optional(),
});

const barPanelSchema = z.object({
  title: z.string(),
  unit: z.string().optional(),
  lower_is_better: z.boolean().optional(),
  items: z.array(barItemSchema),
});

export const newsroomCatalog = defineCatalog(schema, {
  components: {
    Stack: {
      description: "Vertical or horizontal editorial layout stack.",
      slots: ["default"],
      props: z.object({
        direction: z.enum(["column", "row"]).optional(),
        gap: z.number().optional(),
      }),
    },
    Headline: {
      description: "Editorial header with muted goal line, crisp title, thesis, exceptions, and next links.",
      props: z.object({
        title: z.string().optional(),
        thesis: z.string().optional(),
        problem: z.string().optional(),
        status: z.string().optional(),
        exceptions: z.union([z.string(), z.array(z.string())]).optional(),
        where_to_look: z
          .array(
            z.object({
              label: z.string(),
              slug: z.string().optional(),
              why: z.string().optional(),
            })
          )
          .optional(),
      }),
    },
    MetricStrip: {
      description: "Flat horizontal metric row separated by hairline vertical dividers.",
      props: metricStripProps,
    },
    KPIStrip: {
      description: "Backward-compatible alias for MetricStrip.",
      props: metricStripProps,
    },
    Diagram: {
      description: "Auto-laid-out horizontal (LR) or vertical (TD) DAG diagram with takeaway caption.",
      props: z.object({
        title: z.string().optional(),
        takeaway: z.string().optional(),
        direction: z.enum(["LR", "TD"]).optional(),
        nodes: z.array(
          z.object({
            id: z.string(),
            label: z.string(),
            sublabel: z.string().optional(),
            tone: z.string().optional(),
          })
        ),
        edges: z
          .array(
            z.object({
              from: z.string(),
              to: z.string(),
              label: z.string().optional(),
            })
          )
          .optional(),
      }),
    },
    BarChart: {
      description: "Horizontal bar chart or small-multiples panels with direct value labels and winner highlight.",
      props: z.object({
        title: z.string().optional(),
        takeaway: z.string().optional(),
        unit: z.string().optional(),
        lower_is_better: z.boolean().optional(),
        items: z.array(barItemSchema).optional(),
        panels: z.array(barPanelSchema).optional(),
      }),
    },
    Comparison: {
      description: "Restrained editorial comparison table with subtle highlighted cells.",
      props: z.object({
        title: z.string().optional(),
        takeaway: z.string().optional(),
        columns: z.array(z.string()),
        rows: z.array(
          z.object({
            label: z.string(),
            values: z.array(z.union([z.string(), z.number(), z.null()])),
            highlight: z.union([z.number(), z.array(z.number())]).optional(),
          })
        ),
      }),
    },
    Evidence: {
      description: "Inline or repository-fetched code/text excerpt with takeaway caption.",
      props: evidenceProps,
    },
    FileCard: {
      description: "Backward-compatible alias for Evidence.",
      props: evidenceProps,
    },
    WorkstreamList: {
      description: "Clean typographic workstream rows separated by hairline rules.",
      props: workstreamListProps,
    },
    WorkstreamGrid: {
      description: "Backward-compatible alias for WorkstreamList.",
      props: workstreamListProps,
    },
    DataTable: {
      description: "Sortable and filterable inline data table.",
      props: z.object({
        title: z.string().optional(),
        takeaway: z.string().optional(),
        columns: z
          .array(
            z.union([
              z.string(),
              z.object({
                key: z.string(),
                label: z.string().optional(),
              }),
            ])
          )
          .optional(),
        rows: z.array(z.record(z.string(), z.unknown())),
        sort_by: z.string().optional(),
        sort_dir: z.enum(["asc", "desc"]).optional(),
        max_rows: z.number().optional(),
      }),
    },
    Markdown: {
      description: "Clean editorial markdown with clickable SHAs and issue links.",
      props: z.object({
        text: z.string().optional(),
        content: z.string().optional(),
      }),
    },
    Callout: {
      description: "Restrained left-border editorial note or short bulleted caveats.",
      props: z.object({
        title: z.string().optional(),
        text: z.string().optional(),
        items: z.array(z.string()).optional(),
        tone: z.enum(["info", "ok", "warn", "bad"]).optional(),
      }),
    },
    HtmlWidget: {
      description: "Sandboxed HTML/SVG iframe widget with strict CSP.",
      props: z.object({
        title: z.string().optional(),
        takeaway: z.string().optional(),
        html: z.string().optional(),
        path: z.string().optional(),
        commit: z.string().optional(),
        height: z.number().optional(),
      }),
    },
  },
  actions: {},
});
