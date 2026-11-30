import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import Handlebars from "handlebars";
import {
  PDFBool,
  PDFDocument,
  PDFName,
  PDFString,
  rgb,
  StandardFonts,
} from "pdf-lib";
import puppeteer, { type Browser } from "puppeteer-core";

import { loadPdfLogoDataUri } from "./blob-assets";
import type { DataQualityReportEmailProps } from "../types/dq-report";

export interface ValueMapRow {
  src: string;
  dst: string;
  count: string;
  pct: string;
}

export interface PDFReportData extends DataQualityReportEmailProps {
  generatedDate: string;
  uploadedFileName: string;
  entity?: { plural: string; lowerPlural: string; lowerSingular: string };
  uploadMetadata?: Record<string, string | number | null | undefined>;
  /** From facility profile ``portal.metadata``; preferred over hardcoded rows. */
  metadataFields?: Array<{ name: string; label: string }>;
  /** From facility profile; when false, connectivity value maps are omitted. */
  enableConnectivity?: boolean;
  valueMaps?: {
    education?: ValueMapRow[];
    electricity?: ValueMapRow[];
    connectivity?: ValueMapRow[];
  };
  schoolsCreated?: number | string | null;
  schoolsUpdated?: number | string | null;
}

type Check = {
  assertion?: string;
  column?: string;
  count_failed?: number;
  count_overall?: number;
  count_passed?: number;
};

type TableRow = { label: string; alerts: string; priority: string };
type TableSection = { title: string; rows: TableRow[] };

const SECTION_ALIASES: Record<string, string[]> = {
  critical: ["critical_checks", "critical_error_check"],
  duplicates: ["duplicate_checks", "duplicate checks", "duplicate_rows_checks"],
  location: ["location_checks", "location checks", "geospatial_checks"],
  domain: ["domain_checks", "domain checks"],
  missing: ["missing_value_checks", "missing value checks", "completeness_checks"],
  precision: ["precision_checks", "precision checks"],
};

function getSection(dq: Record<string, unknown>, key: keyof typeof SECTION_ALIASES): Check[] {
  for (const candidate of SECTION_ALIASES[key]) {
    const v = dq[candidate];
    if (Array.isArray(v)) return v as Check[];
  }
  return [];
}

function findCheck(
  checks: Check[],
  assertion: string,
  column?: string
): Check | undefined {
  return checks.find(
    (c) =>
      c.assertion === assertion &&
      (column === undefined || c.column === column)
  );
}

function failedCount(check: Check | undefined): number {
  return Number(check?.count_failed ?? 0) || 0;
}

/** Warning-tier checks: count_failed is scoped to approved rows in dq-summary. */
function warningCount(check: Check | undefined): number {
  return failedCount(check);
}

function failedAcrossColumns(
  checks: Check[],
  assertion: string,
  columns: string[]
): number {
  return Math.max(
    ...columns.map((col) => failedCount(findCheck(checks, assertion, col))),
    0
  );
}

function warningAcrossColumns(
  checks: Check[],
  assertion: string,
  columns: string[]
): number {
  return Math.max(
    ...columns.map((col) => warningCount(findCheck(checks, assertion, col))),
    0
  );
}

const fmt = (n: number): string =>
  Number.isFinite(n) ? Math.round(n).toLocaleString("en-US") : "0";

const pctOf = (part: number, total: number): string => {
  if (total <= 0) return "0%";
  return `${((part / total) * 100).toFixed(1)}%`;
};

const pctParen = (part: number, total: number): string =>
  `(${pctOf(part, total)})`;

const emDash = "—";

function strMeta(
  meta: Record<string, string | number | null | undefined> | undefined,
  key: string
): string {
  const v = meta?.[key];
  if (v === null || v === undefined || String(v).trim() === "") return emDash;
  return String(v);
}

function collectionDomainLabel(entity: {
  lowerSingular: string;
}): string {
  if (entity.lowerSingular === "school") return "School";
  if (entity.lowerSingular === "health facility") return "Health";
  return entity.lowerSingular.replace(/\b\w/g, (c) => c.toUpperCase());
}

/** Legacy fixed rows for non-facility / pre-profile uploads. */
function buildLegacyMetadataRows(
  meta: Record<string, string | number | null | undefined> | undefined,
  entity: { plural: string; lowerSingular: string }
) {
  const isSchool = entity.lowerSingular === "school";
  const domain = collectionDomainLabel(entity);
  const idLabel = isSchool
    ? "School ID Type"
    : "Primary record / facility ID type";
  const infoSystemLabel = isSchool
    ? "Name of the EMIS System"
    : entity.lowerSingular === "health facility"
      ? "Name of the DHIS System"
      : "National facility information system";
  const frequencyLabel = `Frequency of ${domain} Data Collection`;

  return [
    { label: "Description", value: strMeta(meta, "description") },
    { label: "Data Focal Point Name", value: strMeta(meta, "focal_point_name") },
    { label: "Data Focal Point Email", value: strMeta(meta, "focal_point_contact") },
    { label: "Data Owner", value: strMeta(meta, "data_owner") },
    { label: "Year of Data Collection", value: strMeta(meta, "year_of_data_collection") },
    {
      label: "Data Collection Modality",
      value: strMeta(meta, "modality_of_data_collection"),
    },
    { label: idLabel, value: strMeta(meta, "school_ids_type") },
    {
      label: infoSystemLabel,
      value: strMeta(meta, "emis_system_name") || strMeta(meta, "emis_system"),
    },
    {
      label: frequencyLabel,
      value: strMeta(meta, "frequency_of_school_data_collection"),
    },
    {
      label: "Next Collection",
      value: strMeta(meta, "next_school_data_collection"),
    },
  ];
}

function buildMetadataRows(
  meta: Record<string, string | number | null | undefined> | undefined,
  entity: { plural: string; lowerSingular: string },
  fields?: Array<{ name: string; label: string }>
) {
  if (fields && fields.length > 0) {
    return fields.map((field) => ({
      label: field.label,
      value: strMeta(meta, field.name),
    }));
  }
  return buildLegacyMetadataRows(meta, entity);
}

const PAGE_CONTENT_TOP = 69;
const PAGE_CONTENT_BOTTOM = 790;
/** Keep tables clear of the page footer band. */
const PAGE_CONTENT_SAFE_BOTTOM = PAGE_CONTENT_BOTTOM - 12;
const PAGE2_MAPS_TABLE_START = 258;
const SECTION_GAP = 16;
const MAP_TABLE_HEAD = 28;
const MAP_ROW_HEIGHT = 24;
const META_TABLE_HEAD = 36;
const META_ROW_HEIGHT = 24;

/** Map rows with long source labels wrap to two lines in the 160pt column. */
function estimateMapRowHeight(row: ValueMapRow): number {
  const len = row.src?.length ?? 0;
  if (len > 35) return 40;
  if (len > 20) return 32;
  return MAP_ROW_HEIGHT;
}

function mapTableHeight(rowCount: number, rows?: ValueMapRow[]): number {
  if (rowCount <= 0) return 0;
  if (rows && rows.length > 0) {
    const body = rows
      .slice(0, rowCount)
      .reduce((sum, row) => sum + estimateMapRowHeight(row), 0);
    return MAP_TABLE_HEAD + body;
  }
  return MAP_TABLE_HEAD + rowCount * MAP_ROW_HEIGHT;
}

function maxMapRowsThatFit(rows: ValueMapRow[], maxHeight: number): number {
  if (maxHeight < MAP_TABLE_HEAD || rows.length === 0) return 0;
  let used = MAP_TABLE_HEAD;
  let count = 0;
  for (const row of rows) {
    const rowH = estimateMapRowHeight(row);
    if (used + rowH > maxHeight) break;
    used += rowH;
    count++;
  }
  return count;
}

function splitConnectivityForPage2(
  rows: ValueMapRow[],
  connectivityTop: number
): { page2: ValueMapRow[]; overflow: ValueMapRow[] } {
  const avail = PAGE_CONTENT_SAFE_BOTTOM - connectivityTop;
  const maxRows = maxMapRowsThatFit(rows, avail);
  if (maxRows <= 0) return { page2: [], overflow: rows };
  if (rows.length <= maxRows) return { page2: rows, overflow: [] };
  return { page2: rows.slice(0, maxRows), overflow: rows.slice(maxRows) };
}

function metadataTableHeight(
  rows: Array<{ label: string; value: string }>
): number {
  const body = rows.reduce((sum, row) => {
    const len = row.value.length;
    if (len > 120) return sum + 48;
    if (len > 60) return sum + 36;
    return sum + META_ROW_HEIGHT;
  }, 0);
  return META_TABLE_HEAD + body;
}

type TailPageLayout = {
  connectivity: ValueMapRow[];
  includeMetadata: boolean;
};

/** Paginate connectivity overflow + metadata across pages 3+ without splitting tables mid-page. */
function layoutTailPages(
  connectivityOverflow: ValueMapRow[],
  metadataRows: Array<{ label: string; value: string }>
): TailPageLayout[] {
  const metaH = metadataTableHeight(metadataRows);
  const needMeta = metadataRows.length > 0;
  const pages: TailPageLayout[] = [];
  let connIdx = 0;

  const pageAvail = () => PAGE_CONTENT_SAFE_BOTTOM - PAGE_CONTENT_TOP;
  const metaPlaced = () => pages.some((p) => p.includeMetadata);

  while (
    connIdx < connectivityOverflow.length ||
    (needMeta && !metaPlaced())
  ) {
    const remaining = connectivityOverflow.length - connIdx;
    const metaStillNeeded = needMeta && !metaPlaced();

    const remainingSlice = connectivityOverflow.slice(connIdx);

    if (metaStillNeeded && remaining > 0) {
      const connBudget = pageAvail() - SECTION_GAP - metaH;
      const take = maxMapRowsThatFit(remainingSlice, connBudget);
      if (take > 0) {
        pages.push({
          connectivity: connectivityOverflow.slice(connIdx, connIdx + take),
          includeMetadata: true,
        });
        connIdx += take;
        continue;
      }
    }

    if (remaining > 0) {
      const take = maxMapRowsThatFit(remainingSlice, pageAvail());
      if (take <= 0) break;
      pages.push({
        connectivity: connectivityOverflow.slice(connIdx, connIdx + take),
        includeMetadata: false,
      });
      connIdx += take;
      continue;
    }

    if (metaStillNeeded) {
      pages.push({ connectivity: [], includeMetadata: true });
      continue;
    }

    break;
  }

  return pages;
}

function buildPostPage2Sections(
  tailLayouts: TailPageLayout[]
): Array<{
  connectivity: ValueMapRow[];
  includeMetadata: boolean;
  connectivityTop: number;
  metadataTop: number;
  pageNum: string;
}> {
  let pageNum = 3;
  return tailLayouts.map((layout) => {
    const connectivityTop = PAGE_CONTENT_TOP;
    const metadataTop = layout.includeMetadata
      ? layout.connectivity.length > 0
        ? connectivityTop +
          mapTableHeight(layout.connectivity.length, layout.connectivity) +
          SECTION_GAP
        : PAGE_CONTENT_TOP
      : 0;
    return {
      ...layout,
      connectivityTop,
      metadataTop,
      pageNum: String(pageNum++).padStart(2, "0"),
    };
  });
}

// Dev: src/lib/.. → src/templates. Prod bundle: dist/index.mjs → dist/templates.
const HERE = path.dirname(fileURLToPath(import.meta.url));
const TEMPLATE_PATH = [
  path.resolve(HERE, "templates", "dq-report.html"),
  path.resolve(HERE, "..", "templates", "dq-report.html"),
].find((p) => fs.existsSync(p))!;

let cachedTemplate: HandlebarsTemplateDelegate | null = null;
let cachedTemplateMtimeMs = 0;
let cachedBrowser: Browser | null = null;

function loadTemplate(): HandlebarsTemplateDelegate {
  const stat = fs.statSync(TEMPLATE_PATH);
  if (!cachedTemplate || stat.mtimeMs !== cachedTemplateMtimeMs) {
    const raw = fs.readFileSync(TEMPLATE_PATH, "utf-8");
    cachedTemplate = Handlebars.compile(raw, { noEscape: false });
    cachedTemplateMtimeMs = stat.mtimeMs;
  }
  return cachedTemplate;
}

async function getBrowser(): Promise<Browser> {
  if (cachedBrowser && cachedBrowser.connected) return cachedBrowser;
  const executablePath =
    process.env.PUPPETEER_EXECUTABLE_PATH || "/usr/bin/chromium-browser";
  cachedBrowser = await puppeteer.launch({
    executablePath,
    headless: true,
    args: [
      "--no-sandbox",
      "--disable-setuid-sandbox",
      "--disable-dev-shm-usage",
      "--disable-gpu",
      "--font-render-hinting=none",
    ],
  });
  return cachedBrowser;
}

async function buildContext(data: PDFReportData) {
  const dq = (data.dataQualityCheck ?? {}) as Record<string, unknown>;
  const summary =
    (dq["summary"] as {
      rows?: number;
      rows_passed?: number | null;
      rows_failed?: number | null;
      rows_passed_with_warnings?: number | null;
      count_facilities_low_precision_coordinates?: number | null;
      count_duplicate_facility_id?: number | null;
      facilities_created?: number | null;
      facilities_updated?: number | null;
    } | undefined) ?? {};

  const crit = getSection(dq, "critical");
  const dupChecks = getSection(dq, "duplicates");
  const locChecks = getSection(dq, "location");
  const precChecks = getSection(dq, "precision");

  const entity = data.entity ?? {
    plural: "Facilities",
    lowerPlural: "facilities",
    lowerSingular: "facility",
  };
  const ep = entity.plural;
  const es = entity.lowerSingular;
  const isSchool = es === "school";
  const levelWord = isSchool ? "educational level" : "level";
  const levelMapTitle = isSchool ? "Education level" : "Facility level";
  const enableConnectivity = data.enableConnectivity ?? isSchool;

  const uploaded = Number(summary.rows ?? 0) || 0;
  const approved = Number(
    summary.rows_passed ?? Math.max(uploaded - Number(summary.rows_failed ?? 0), 0)
  );
  const rejected = Number(summary.rows_failed ?? Math.max(uploaded - approved, 0));

  const missingCoords = failedAcrossColumns(crit, "is_null_optional", [
    "latitude",
    "longitude",
  ]);
  const missingName = failedCount(
    findCheck(crit, "is_null_optional", "facility_name")
  );
  const missingEduLevel = failedCount(
    findCheck(crit, "is_null_optional", "facility_level")
  );
  const outsideCountry = failedCount(findCheck(crit, "is_not_within_country"));
  const missingSchoolIds = failedCount(
    findCheck(crit, "is_null_mandatory", "facility_id_govt")
  );
  // Prefer deduped govt-ID count from dq-summary; else per-check count.
  const dupSchoolIds =
    typeof summary.count_duplicate_facility_id === "number"
      ? summary.count_duplicate_facility_id
      : failedCount(findCheck(dupChecks, "duplicate", "facility_id_govt"));
  const lowPrecision =
    typeof summary.count_facilities_low_precision_coordinates === "number"
      ? summary.count_facilities_low_precision_coordinates
      : warningAcrossColumns(precChecks, "precision", ["latitude", "longitude"]);
  const highDensity = warningCount(
    findCheck(locChecks, "is_facility_density_greater_than_5")
  );
  // Dagster names the location-only duplicate check specially: its assertion is
  // "duplicate_location_rows" (not "duplicate_set-location_id").
  const sameLocation = warningCount(
    findCheck(locChecks, "duplicate_location_rows", "location_id")
  );
  const nameEduLoc = warningCount(
    findCheck(
      locChecks,
      "duplicate_set",
      "facility_name_facility_level_location_id"
    )
  );
  const allExceptCode = warningCount(
    findCheck(dupChecks, "duplicate_all_except_facility_code")
  );
  const nameLevel110 = warningCount(
    findCheck(locChecks, "duplicate_name_level_within_110m_radius")
  );
  const similarNameLevel110 = warningCount(
    findCheck(locChecks, "duplicate_similar_name_same_level_within_110m_radius")
  );

  // null/absent means "not computed upstream" — only a real number is exact.
  const rowsPassedWithWarnings =
    typeof summary.rows_passed_with_warnings === "number"
      ? summary.rows_passed_with_warnings
      : undefined;
  const hasExactApprovedWithWarnings = rowsPassedWithWarnings !== undefined;

  // KPI: unique approved rows with at least one warning (from dq-summary when available).
  const approvedWithWarnings =
    rowsPassedWithWarnings ??
    Math.max(
      lowPrecision,
      highDensity,
      allExceptCode,
      nameEduLoc,
      sameLocation,
      nameLevel110,
      similarNameLevel110
    );

  // Warnings apply only to approved (passed) rows — never to rejected.
  const warningsForDonut = Math.min(approvedWithWarnings, approved);

  const safeDenom = uploaded > 0 ? uploaded : 1;
  const circumference = 383.27;
  const rejArc = (rejected / safeDenom) * circumference;
  const warnArc = (warningsForDonut / safeDenom) * circumference;

  // Red tick at top-left (Figma). Amber follows clockwise after the rejected
  // slice so mustard never overlaps the red rejected band.
  const rejRotate = -96;
  const warnRotate =
    rejArc > 0.01 ? rejRotate + (rejArc / circumference) * 360 : -90;

  const idSectionTitle = isSchool ? "School IDs" : "Record IDs";

  const rejectedSections: TableSection[] = [
    {
      title: "Coordinates",
      rows: [
        {
          label: `${ep} with missing coordinates`,
          alerts: fmt(missingCoords),
          priority: "High",
        },
        {
          label: `${ep} with coordinates outside the country's limits`,
          alerts: fmt(outsideCountry),
          priority: "High",
        },
      ],
    },
    {
      title: idSectionTitle,
      rows: [
        {
          label: `${ep} with missing ID`,
          alerts: fmt(missingSchoolIds),
          priority: "High",
        },
        {
          label: `${ep} with duplicate ${es} IDs`,
          alerts: fmt(dupSchoolIds),
          priority: "High",
        },
      ],
    },
    {
      title: "Other",
      rows: [
        {
          label: `${ep} with missing names`,
          alerts: fmt(missingName),
          priority: "High",
        },
        {
          label: `${ep} with missing ${levelWord}`,
          alerts: fmt(missingEduLevel),
          priority: "High",
        },
      ],
    },
  ];

  const warningsPage1Sections: TableSection[] = [
    {
      title: "Duplicates",
      rows: [
        {
          label: `${ep} with the same location`,
          alerts: fmt(sameLocation),
          priority: "Medium",
        },
        {
          label: `${ep} with the same name, ${levelWord}, and location`,
          alerts: fmt(nameEduLoc),
          priority: "Medium",
        },
        {
          label: `${ep} identical except for ${es} ID`,
          alerts: fmt(allExceptCode),
          priority: "Medium",
        },
      ],
    },
    {
      title: "Accuracy",
      rows: [
        {
          label: "Low precision coordinates (less than 5 digits)",
          alerts: fmt(lowPrecision),
          priority: "Medium",
        },
      ],
    },
    {
      title: "Other",
      rows: [
        {
          label: `High Density (more than 5 ${entity.lowerPlural} within 500m)`,
          alerts: fmt(highDensity),
          priority: "Low",
        },
      ],
    },
  ];

  const warningsPage2Rows: TableRow[] = [
    {
      label: `${ep} with similar names, ${levelWord}, and location within a radius of 110m`,
      alerts: fmt(nameLevel110),
      priority: "Low",
    },
    {
      label: `${ep} with similar names and the same ${levelWord} within a radius of 110m`,
      alerts: fmt(similarNameLevel110),
      priority: "Low",
    },
  ];

  const valueMaps = data.valueMaps ?? {};
  const educationMaps = valueMaps.education ?? [];
  const electricityMaps = valueMaps.electricity ?? [];
  const connectivityAll = enableConnectivity
    ? (valueMaps.connectivity ?? [])
    : [];

  const hasEducationMaps = educationMaps.length > 0;
  const hasElectricityMaps = electricityMaps.length > 0;
  const hasConnectivityMaps = connectivityAll.length > 0;
  const hasMapsSection =
    hasEducationMaps || hasElectricityMaps || hasConnectivityMaps;

  const metaRaw = data.uploadMetadata ?? {};
  const metadataRows = buildMetadataRows(
    metaRaw,
    entity,
    data.metadataFields
  );

  const schoolsCreatedRaw =
    data.schoolsCreated ?? summary.facilities_created;
  const schoolsUpdatedRaw =
    data.schoolsUpdated ?? summary.facilities_updated;
  const hasCreated =
    schoolsCreatedRaw !== null &&
    schoolsCreatedRaw !== undefined &&
    String(schoolsCreatedRaw).trim() !== "";
  const hasUpdated =
    schoolsUpdatedRaw !== null &&
    schoolsUpdatedRaw !== undefined &&
    String(schoolsUpdatedRaw).trim() !== "";

  let page2NextTop = PAGE2_MAPS_TABLE_START;
  const mapsSectionTop = 193;
  const mapsNoteTop = 213;
  let educationMapsTop = 0;
  let electricityMapsTop = 0;
  let connectivityMapsTop = 0;
  let connectivityPage2: ValueMapRow[] = [];
  let connectivityOverflow: ValueMapRow[] = connectivityAll;

  if (hasMapsSection) {
    if (educationMaps.length > 0) {
      educationMapsTop = page2NextTop;
      page2NextTop += mapTableHeight(educationMaps.length, educationMaps);
    }
    if (electricityMaps.length > 0) {
      electricityMapsTop = page2NextTop;
      page2NextTop += mapTableHeight(electricityMaps.length, electricityMaps);
    }
    if (connectivityAll.length > 0) {
      connectivityMapsTop = page2NextTop;
      const split = splitConnectivityForPage2(
        connectivityAll,
        connectivityMapsTop
      );
      connectivityPage2 = split.page2;
      connectivityOverflow = split.overflow;
      if (connectivityPage2.length > 0) {
        page2NextTop += mapTableHeight(
          connectivityPage2.length,
          connectivityPage2
        );
      }
    }
  }
  const tailLayouts = layoutTailPages(connectivityOverflow, metadataRows);
  const postPage2Pages = buildPostPage2Sections(tailLayouts);

  const pageCount = 2 + postPage2Pages.length;

  return {
    country: data.country,
    uploadedFileName: data.uploadedFileName,
    uploadDate: data.uploadDate,
    uploadId: data.uploadId,
    entity,
    logoDataUri: await loadPdfLogoDataUri(),
    totals: {
      uploaded: fmt(uploaded),
      approved: fmt(approved),
      approvedWithWarnings: fmt(approvedWithWarnings),
      rejected: fmt(rejected),
      approvedPctParen: pctParen(approved, uploaded),
      warningsPctParen: pctParen(approvedWithWarnings, uploaded),
      rejectedPctParen: pctParen(rejected, uploaded),
    },
    donut: {
      centerTotal: fmt(uploaded),
      centerLabel: `${ep} uploaded`,
      rejArc: rejArc.toFixed(2),
      warnArc: warnArc.toFixed(2),
      circumference: circumference.toFixed(2),
      rejRotate: rejRotate.toFixed(2),
      warnRotate: warnRotate.toFixed(2),
    },
    schoolsCreated: hasCreated ? fmt(Number(schoolsCreatedRaw)) : emDash,
    schoolsUpdated: hasUpdated ? fmt(Number(schoolsUpdatedRaw)) : emDash,
    schoolsCreatedIsPlaceholder: !hasCreated,
    schoolsUpdatedIsPlaceholder: !hasUpdated,
    approvedWithWarningsIsApproximate: !hasExactApprovedWithWarnings,
    rejectedSections,
    warningsPage1Sections,
    warningsPage2Rows,
    levelMapTitle,
    educationMaps,
    electricityMaps,
    connectivityPage2,
    postPage2Pages,
    hasEducationMaps,
    hasElectricityMaps,
    hasConnectivityMaps,
    hasMapsSection,
    mapsSectionTop,
    mapsNoteTop,
    educationMapsTop,
    electricityMapsTop,
    connectivityMapsTop,
    metadataRows,
    hasMetadata: metadataRows.some((r) => r.value !== emDash),
    pageCount,
    pageNum: {
      p1: "01",
      p2: "02",
    },
  };
}

export async function renderHtml(data: PDFReportData): Promise<string> {
  const template = loadTemplate();
  return template(await buildContext(data));
}


export async function generateDataQualityReportPDF(
  data: PDFReportData
): Promise<Buffer> {
  const html = await renderHtml(data);

  const browser = await getBrowser();
  const page = await browser.newPage();
  try {
    await page.setContent(html, { waitUntil: "networkidle0" });
    await page.emulateMediaType("print");

    const pdf = await page.pdf({
      format: "A4",
      printBackground: true,
      preferCSSPageSize: true,
      margin: { top: "0", right: "0", bottom: "0", left: "0" },
    });

    return Buffer.from(pdf);
  } finally {
    await page.close();
  }
}

export function formatDateForPDF(date: Date | string): string {
  const d = typeof date === "string" ? new Date(date) : date;
  return d.toLocaleString("en-US", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}
