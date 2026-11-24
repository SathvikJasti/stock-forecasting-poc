#!/usr/bin/env bash
# Download SDUD yearly data for NY/NJ/CA (2015-2025) from data.medicaid.gov, one CSV per state-year.
cd "$(dirname "$0")/input/sdud"
declare -A ID=( [2015]=2fed5758-5fd6-5dbb-8f92-34b3a0c3c8dd [2016]=53cf9f05-97e3-5bd6-a237-bc971e3642d9 [2017]=776a3880-a62d-5990-8b40-4406e6861dbb
 [2018]=a1f3598e-fc71-51aa-8560-78e7e1a61b09 [2019]=daba7980-e219-5996-9bec-90358fd156f1 [2020]=cc318bfb-a9b2-55f3-a924-d47376b32ea3
 [2021]=eec7fbe6-c4c4-5915-b3d0-be5828ef4e9d [2022]=200c2cba-e58d-4a95-aa60-14b99736808d [2023]=d890d3a9-6b00-43fd-8b31-fcba4c8e2909
 [2024]=61729e5a-7aa8-448c-8903-ba3e0cd0ea3c [2025]=158a1baa-5506-400a-8ec3-97756f0b0536 )
for y in "${!ID[@]}"; do for s in NY NJ CA; do
  f="sdud_${y}_${s}.csv"; [ -s "$f" ] && continue
  curl -sf -L -m 600 -o "$f.tmp" "https://data.medicaid.gov/api/1/datastore/query/${ID[$y]}/0/download?conditions%5B0%5D%5Bproperty%5D=state&conditions%5B0%5D%5Bvalue%5D=$s&conditions%5B0%5D%5Boperator%5D=%3D&format=csv" && mv "$f.tmp" "$f" || echo "FAILED $f"
done; done; ls | wc -l
