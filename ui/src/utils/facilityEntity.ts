export type FacilityEntityLabels = {
  /** e.g. "Health Facilities" */
  plural: string;
  /** e.g. "health facilities" */
  lowerPlural: string;
  /** e.g. "health facility" */
  lowerSingular: string;
  /** e.g. "Health Facility Location Map" */
  locationMapTitle: string;
};

const KNOWN: Record<string, FacilityEntityLabels> = {
  school: {
    plural: "Schools",
    lowerPlural: "schools",
    lowerSingular: "school",
    locationMapTitle: "School Location Map",
  },
  health: {
    plural: "Health Facilities",
    lowerPlural: "health facilities",
    lowerSingular: "health facility",
    locationMapTitle: "Health Facility Location Map",
  },
};

function titleCase(value: string): string {
  return value.replace(/\b\w/g, c => c.toUpperCase());
}

/** Build PDF/UI entity wording from facility profile ``facility_type``. */
export function entityLabelsFromFacilityType(
  facilityType: string | null | undefined,
): FacilityEntityLabels {
  const key = (facilityType ?? "school").trim().toLowerCase();
  const known = KNOWN[key];
  if (known) return known;

  const singular = key.replace(/_/g, " ").trim() || "facility";
  const plural = singular.endsWith("s") ? singular : `${singular}s`;
  const singularTitle = titleCase(singular);
  return {
    plural: titleCase(plural),
    lowerPlural: plural,
    lowerSingular: singular,
    locationMapTitle: `${singularTitle} Location Map`,
  };
}

/**
 * Best-effort facility_type from schema_key before the profile loads.
 * ``health_facilities`` → health, ``schools`` → school, ``post_offices`` → post_office.
 */
export function guessFacilityTypeFromSchemaKey(
  schemaKey: string | null | undefined,
): string {
  if (!schemaKey) return "school";
  if (schemaKey === "schools") return "school";
  if (schemaKey === "health_facilities") return "health";
  if (schemaKey.endsWith("_facilities")) {
    return schemaKey.slice(0, -"_facilities".length) || "facility";
  }
  if (schemaKey.endsWith("s") && schemaKey.includes("_")) {
    return schemaKey.replace(/s$/, "");
  }
  return schemaKey;
}

export function entityLabelsForUpload(input: {
  dataset: string;
  schema_key?: string | null;
  facility_type?: string | null;
}): FacilityEntityLabels {
  if (input.dataset === "health" || input.dataset === "health-master") {
    return entityLabelsFromFacilityType("health");
  }
  if (input.dataset === "geolocation") {
    return entityLabelsFromFacilityType(
      input.facility_type ?? guessFacilityTypeFromSchemaKey(input.schema_key),
    );
  }
  return entityLabelsFromFacilityType("school");
}
