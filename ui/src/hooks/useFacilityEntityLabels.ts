import { useMemo } from "react";

import { useQuery } from "@tanstack/react-query";

import { api } from "@/api";
import {
  FacilityEntityLabels,
  entityLabelsForUpload,
} from "@/utils/facilityEntity";

/** Resolve Schools / Health Facilities / … labels for an upload row. */
export function useFacilityEntityLabels(upload: {
  dataset: string;
  schema_key?: string | null;
}): FacilityEntityLabels {
  const schemaKey = upload.dataset === "geolocation" ? upload.schema_key : null;

  const { data: profileQuery } = useQuery({
    queryKey: ["facility-profiles", schemaKey],
    queryFn: () => api.facilityProfiles.get(schemaKey as string),
    enabled: !!schemaKey,
  });

  return useMemo(
    () =>
      entityLabelsForUpload({
        dataset: upload.dataset,
        schema_key: upload.schema_key,
        facility_type: profileQuery?.data?.facility_type,
      }),
    [profileQuery?.data?.facility_type, upload.dataset, upload.schema_key],
  );
}
