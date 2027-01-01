/** A forecast that a customer sends to a supplier, as both of them see it. Each app's generated client fits these. */

export interface Forecast {
  name: string;
  /** Whether each line is an item at one location. */
  by_location: boolean;
  /** The first day of each period. */
  periods: readonly string[];
  /** The day after the last period. */
  until: string;
  /** How many lines it has. */
  lines: number;
}

export interface Line {
  place: number;
  item_code: string;
  own_code: string | null;
  description: string | null;
  unit: string | null;
  location_code: string | null;
  location_name: string | null;
  quantities: readonly number[];
}

/** Lines read at once, which are also the lines drawn at once. */
export const PAGE = 200;
