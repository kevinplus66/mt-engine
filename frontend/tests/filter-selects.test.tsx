import { cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FilterSelects } from "@/components/radar/filter-selects";
import type { FilterOptions } from "@/lib/types";

let mockOptions: FilterOptions | undefined;
let mockError: unknown;

vi.mock("@/hooks/use-filter-options", () => ({
  useFilterOptions: () => ({ data: mockOptions, error: mockError }),
}));

type TestFilters = Parameters<
  React.ComponentProps<typeof FilterSelects>["onFiltersChange"]
>[0];

function makeOptions(countries: FilterOptions["countries"]): FilterOptions {
  return {
    categories: [],
    standards: [],
    videoCodecs: [],
    audioCodecs: [],
    sources: [],
    countries,
  };
}

function renderSelects(
  countries: number[],
  onFiltersChange: (filters: TestFilters) => void,
) {
  return render(
    <FilterSelects
      mode="normal"
      filters={{
        standards: [],
        videoCodecs: [],
        audioCodecs: [],
        sources: [],
        countries,
        discount: "",
      }}
      onFiltersChange={onFiltersChange}
    />,
  );
}

describe("FilterSelects country option availability", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    mockOptions = undefined;
    mockError = undefined;
  });

  it("clears a stale country filter once options load empty", async () => {
    mockOptions = makeOptions([]);
    const onFiltersChange = vi.fn();

    renderSelects([5], onFiltersChange);

    await waitFor(() => {
      expect(onFiltersChange).toHaveBeenCalled();
    });
    const nextFilters = onFiltersChange.mock.calls[0][0];
    expect(nextFilters.countries).toEqual([]);
  });

  it("clears a stale country filter when options fail to load", async () => {
    mockError = new Error("network down");
    const onFiltersChange = vi.fn();

    renderSelects([5], onFiltersChange);

    await waitFor(() => {
      expect(onFiltersChange).toHaveBeenCalled();
    });
    const nextFilters = onFiltersChange.mock.calls[0][0];
    expect(nextFilters.countries).toEqual([]);
  });

  it("keeps the country filter while options are still loading", () => {
    const onFiltersChange = vi.fn();

    renderSelects([5], onFiltersChange);

    expect(onFiltersChange).not.toHaveBeenCalled();
  });

  it("keeps an active country filter when options are available", () => {
    mockOptions = makeOptions([{ id: 5, name_zh: "日本", name_en: "Japan" }]);
    const onFiltersChange = vi.fn();

    renderSelects([5], onFiltersChange);

    expect(onFiltersChange).not.toHaveBeenCalled();
  });
});
