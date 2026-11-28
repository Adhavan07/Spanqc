import { NextResponse } from "next/server";
import { db } from "@/lib/server/db";
import { extractRequestAuth, validateDBSession } from "@/lib/server/auth/session";
import { validateOrigin } from "@/lib/server/auth/csrf";
import { hasPermission } from "@/lib/server/auth/rbac";
import {
  createQCJob,
  QuotaExceededError,
  JobBridgeError,
} from "@/lib/server/qc/job-bridge";
import { DocumentValidationError } from "@/lib/server/qc/validator";

export async function GET(request: Request) {
  const auth = extractRequestAuth(request);
  if (!auth.token) {
    return NextResponse.json({ detail: "Authentication required." }, { status: 401 });
  }
  const session = await validateDBSession(auth.token);
  if (!session) {
    return NextResponse.json({ detail: "Authentication required." }, { status: 401 });
  }

  const jobs = await db.qCJob.findMany({
    where: { tenantId: session.tenantId },
    include: { project: true },
    orderBy: { createdAt: "desc" },
    take: 50,
  });

  const items = jobs.map((j) => {
    let qualityScore = j.overallOutcome === "PASS" ? 100 : 0;
    let totalDiscrepancies = 0;
    let criticalCount = 0;
    let majorCount = 0;
    let minorCount = 0;
    if (j.resultReportJson) {
      try {
        const rep = JSON.parse(j.resultReportJson);
        const fnd = Array.isArray(rep.rule_findings) ? rep.rule_findings : [];
        totalDiscrepancies = fnd.length;
        criticalCount = fnd.filter((f: any) => f.severity === "CRITICAL").length;
        majorCount = fnd.filter((f: any) => f.severity === "MAJOR" || f.severity === "HIGH").length;
        minorCount = fnd.filter((f: any) => f.severity === "MINOR" || f.severity === "MEDIUM").length;
        qualityScore =
          rep.quality_score ??
          rep.segmentation_pipeline?.validation_summary?.overall_score ??
          (j.overallOutcome === "PASS" ? 100 : Math.max(40, 100 - criticalCount * 12 - majorCount * 4));
      } catch {
        // Malformed report JSON falls back to 0 summary counts
      }
    }
    return {
      id: j.id,
      project_id: j.projectId,
      project_name: j.project?.name || "Inspection Project",
      document_name: j.documentName,
      document_sha256: j.documentSha256,
      standard: j.standard,
      status: j.status,
      overall_result:
        j.overallOutcome === "NOT_VERIFIED"
          ? "NOT_VERIFIED"
          : j.overallOutcome === "PASS"
            ? "PASS"
            : j.overallOutcome === "FAIL"
              ? "FAIL"
              : j.overallOutcome === "REVIEW"
                ? "REVIEW"
                : "PENDING",
      quality_score: qualityScore,
      total_discrepancies: totalDiscrepancies,
      critical_count: criticalCount,
      major_count: majorCount,
      minor_count: minorCount,
      page_count: j.totalPageCount,
      created_at: j.createdAt.toISOString(),
    };
  });

  return NextResponse.json({ items });
}

export async function POST(request: Request) {
  // 1. Authenticate server-side
  const auth = extractRequestAuth(request);
  if (!auth.token) {
    return NextResponse.json(
      { detail: "Authentication required." },
      { status: 401 }
    );
  }

  // 2. CSRF Guard: Validate Origin/Referer on cookie-authenticated mutating requests
  if (auth.authType === "cookie" && !validateOrigin(request)) {
    return NextResponse.json(
      { detail: "Cross-origin request blocked." },
      { status: 403 }
    );
  }

  const session = await validateDBSession(auth.token);
  if (!session) {
    return NextResponse.json(
      { detail: "Authentication required." },
      { status: 401 }
    );
  }

  // 3. RBAC: Enforce qc:execute permission (ADMIN and ENGINEER permitted; REVIEWER denied)
  if (!hasPermission(session.user.role, "qc:execute")) {
    return NextResponse.json(
      { detail: "Forbidden: Insufficient permissions to execute QC analysis jobs." },
      { status: 403 }
    );
  }

  // 4. Derive tenant identity EXCLUSIVELY from authenticated session
  // Caller-controlled headers or request-body tenant IDs are ignored to prevent tenant spoofing
  const tenantId = session.tenantId;
  const userId = session.user.id;

  try {
    const formData = await request.formData().catch(() => null);
    if (!formData) {
      return NextResponse.json(
        { detail: "Malformed multipart form data." },
        { status: 400 }
      );
    }

    const file = formData.get("file");
    if (!file || typeof file === "string" || !(file instanceof Blob)) {
      return NextResponse.json(
        { detail: "Missing or invalid file. A valid schematic document is required." },
        { status: 400 }
      );
    }

    const rawProjectId = formData.get("projectId") || formData.get("project_id");
    const projectId = typeof rawProjectId === "string" ? rawProjectId.trim() : "";
    if (!projectId) {
      return NextResponse.json(
        { detail: "Project ID is required." },
        { status: 400 }
      );
    }

    const standard =
      typeof formData.get("standard") === "string"
        ? (formData.get("standard") as string).trim()
        : "IPC/WHMA-A-620D";

    const expectedNetlistJson =
      typeof formData.get("expected_netlist_json") === "string"
        ? (formData.get("expected_netlist_json") as string).trim()
        : null;

    let specificationIsComplete: boolean | null = null;
    if (formData.has("specification_is_complete")) {
      const val = formData.get("specification_is_complete");
      specificationIsComplete = val === "true" || val === "1";
    }

    let extractionIsVerified: boolean | null = null;
    if (formData.has("extraction_is_verified")) {
      const val = formData.get("extraction_is_verified");
      extractionIsVerified = val === "true" || val === "1";
    }

    const scopeDescription =
      typeof formData.get("scope_description") === "string"
        ? (formData.get("scope_description") as string).trim()
        : null;

    const promptVersion =
      typeof formData.get("promptVersion") === "string"
        ? (formData.get("promptVersion") as string).trim()
        : "extract_v2";

    // Idempotency key from header or form field
    const idempotencyKey =
      request.headers.get("idempotency-key") ||
      (typeof formData.get("idempotency_key") === "string"
        ? (formData.get("idempotency_key") as string).trim()
        : null);

    // Read file bytes safely into Buffer
    const arrayBuffer = await file.arrayBuffer();
    const fileBuffer = Buffer.from(arrayBuffer);

    // Read optional redrawn delivery output package (e.g. ZIP bundle of SVGs/JPGs, or single SVG/JPG)
    const outputFile = formData.get("outputFile") || formData.get("output_file");
    let outputFileBuffer: Buffer | undefined;
    let outputFilename: string | undefined;

    if (outputFile && typeof outputFile !== "string" && outputFile instanceof Blob) {
      const outputArrayBuffer = await outputFile.arrayBuffer();
      outputFileBuffer = Buffer.from(outputArrayBuffer);
      outputFilename = (outputFile as File).name || "delivery_output_package.zip";
    }

    // Read optional delivery output manifest (lightweight client-extracted text/sheet metadata)
    const rawManifest = formData.get("output_manifest_json") || formData.get("outputManifestJson");
    let outputManifest: any = null;
    if (typeof rawManifest === "string" && rawManifest.trim()) {
      try {
        outputManifest = JSON.parse(rawManifest);
        if (!outputFilename && outputManifest?.outputFilename) {
          outputFilename = outputManifest.outputFilename;
        }
      } catch {
        outputManifest = null;
      }
    }

    const autoDispatch =
      request.headers.get("x-spanqc-disable-dispatch") === "true"
        ? false
        : undefined;

    // 5. Create job with content-level validation, atomic quota reservation, and safe storage
    const { job, isDuplicate, quotaReserved } = await createQCJob({
      tenantId,
      projectId,
      userId,
      fileBuffer,
      originalFilename: (file as File).name || "uploaded_drawing.pdf",
      outputFileBuffer,
      outputFilename,
      outputManifest,
      standard,
      expectedNetlistJson,
      specificationIsComplete,
      extractionIsVerified,
      scopeDescription,
      idempotencyKey,
      autoDispatch,
    });

    return NextResponse.json(
      {
        job_id: job.id,
        status: job.status,
        document_name: job.documentName,
        document_sha256: job.documentSha256,
        standard: job.standard,
        quota_reserved: quotaReserved,
        created_at: job.createdAt.toISOString(),
        message: isDuplicate
          ? "Idempotent request: returning existing job."
          : "QC analysis job accepted and queued for processing.",
      },
      { status: isDuplicate ? 200 : 201 }
    );
  } catch (err: any) {
    if (err instanceof DocumentValidationError) {
      return NextResponse.json({ detail: err.message }, { status: err.statusCode });
    }
    if (err instanceof QuotaExceededError) {
      return NextResponse.json({ detail: err.message }, { status: 402 });
    }
    if (err instanceof JobBridgeError) {
      return NextResponse.json({ detail: err.message }, { status: err.statusCode });
    }

    console.error("[QC_JOB_CREATE_ERROR]", err);
    return NextResponse.json(
      { detail: err?.message || "Internal server error occurred while creating QC job." },
      { status: 500 }
    );
  }
}
