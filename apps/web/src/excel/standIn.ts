/** A small stand-in for Excel and Office, for tests: the parts of Office.js that the pane uses, over a workbook that is
 * plain data. It is as strict as Excel where a mistake would only show there: nothing is written or read before
 * `sync`, nothing is read that was not loaded, a text that starts with "=" is a formula unless it has an apostrophe
 * before it, and numbers keep 15 digits.
 *
 * It is not Excel. What only Excel can say is in docs/04-operations/excel-add-in.md. */

export interface StandInCell {
  value: string | number;
  formula?: string;
}
export interface StandInTable {
  id: string;
  row: number;
  column: number;
  height: number; // with the titles
  width: number;
}
export interface StandInSheet {
  cells: StandInCell[][];
  tables: StandInTable[];
}
export interface StandInWorkbook {
  sheets: StandInSheet[];
  active: number;
  settings: Record<string, string>;
  parts: Record<string, string>;
  /** How many ids were given. */
  ids: number;
}

export const emptyWorkbook = (): StandInWorkbook => ({
  sheets: [{ cells: [], tables: [] }],
  active: 0,
  settings: {},
  parts: {},
  ids: 0,
});

/** Puts `Office` and `Excel` in the page. It uses nothing from outside itself: the browser test sends its source to the
 * page in place of Microsoft's script. The dialog is a window of the browser. */
export function installStandIn(book: StandInWorkbook): void {
  interface Context {
    queue: (() => void)[];
    sync: () => Promise<void>;
  }
  type Loadable = Record<string, unknown>;

  const id = () => {
    book.ids += 1;
    return `{${String(book.ids).padStart(8, "0")}}`;
  };
  const cellAt = (sheet: StandInSheet, row: number, column: number): StandInCell => {
    while (sheet.cells.length <= row) sheet.cells.push([]);
    const line = sheet.cells[row] ?? [];
    while (line.length <= column) line.push({ value: "" });
    return line[column] ?? { value: "" };
  };
  const enter = (cell: StandInCell, input: unknown) => {
    delete cell.formula;
    if (typeof input === "number") cell.value = Number(input.toPrecision(15));
    else {
      const text = String(input);
      if (text.startsWith("=")) {
        cell.formula = text;
        const sum = /^=(\d+(?:\.\d+)?)\+(\d+(?:\.\d+)?)$/.exec(text);
        cell.value = sum === null ? "#NAME?" : Number(sum[1]) + Number(sum[2]);
      } else cell.value = text.startsWith("'") ? text.slice(1) : text;
    }
  };
  /** An object whose properties are there once they were loaded and the batch ran. */
  const loadable = (
    context: Context,
    read: Record<string, () => unknown>,
    rest: object,
    set?: (values: unknown[][]) => void,
  ) => {
    const loaded: Loadable = {};
    const made = {
      load: (names: string) => {
        context.queue.push(() => {
          for (const name of names.split(",")) {
            const [head = ""] = name.trim().split("/");
            loaded[head] = read[head]?.();
          }
        });
      },
    };
    for (const name of Object.keys(read))
      Object.defineProperty(made, name, {
        configurable: true,
        get: () => {
          if (!(name in loaded)) throw new Error(`${name} was read before it was loaded`);
          return loaded[name];
        },
        set,
      });
    return Object.defineProperties(made, Object.getOwnPropertyDescriptors(rest));
  };

  interface Area {
    sheet: () => StandInSheet;
    at: () => { row: number; column: number; height: number; width: number };
  }
  const rangeOf = (context: Context, { sheet, at }: Area) => {
    const read = (what: (cell: StandInCell) => unknown) => () => {
      const { row, column, height, width } = at();
      return Array.from({ length: height }, (_, down) =>
        Array.from({ length: width }, (_, right) =>
          what(cellAt(sheet(), row + down, column + right)),
        ),
      );
    };
    const write = (values: unknown[][]) => {
      const copy = values.map((line) => [...line]);
      context.queue.push(() => {
        const { row, column, height, width } = at();
        if (copy.length !== height || copy.some((line) => line.length !== width))
          throw new Error("the values are not of the size of the range");
        copy.forEach((line, down) => {
          line.forEach((value, right) => {
            enter(cellAt(sheet(), row + down, column + right), value);
          });
        });
      });
    };
    const range = loadable(
      context,
      { values: read(({ value }) => value), formulas: read((cell) => cell.formula ?? cell.value) },
      {
        numberFormat: "",
        format: { autofitColumns: () => undefined },
        getColumn: (place: number) =>
          rangeOf(context, {
            sheet,
            at: () => ({ ...at(), column: at().column + place, width: 1 }),
          }),
      },
      write,
    );
    return Object.assign(range, { area: at }) as object;
  };
  const tableOf = (context: Context, sheet: () => StandInSheet, table: () => StandInTable) =>
    loadable(
      context,
      { id: () => table().id },
      {
        isNullObject: false,
        getHeaderRowRange: () => rangeOf(context, { sheet, at: () => ({ ...table(), height: 1 }) }),
        getDataBodyRange: () =>
          rangeOf(context, {
            sheet,
            at: () => ({ ...table(), row: table().row + 1, height: table().height - 1 }),
          }),
      },
    );
  const sheetOf = (context: Context, sheet: () => StandInSheet) => ({
    activate: () => {
      context.queue.push(() => {
        book.active = book.sheets.indexOf(sheet());
      });
    },
    getCell: (row: number, column: number) => ({
      getResizedRange: (down: number, right: number) =>
        rangeOf(context, {
          sheet,
          at: () => ({ row, column, height: down + 1, width: right + 1 }),
        }),
    }),
    tables: loadable(
      context,
      {
        items: () =>
          sheet().tables.map((table) => {
            const known = tableOf(context, sheet, () => table);
            Object.defineProperty(known, "id", { value: table.id }); // `items/id` loads it too
            return known;
          }),
      },
      {
        add: (range: { area: Area["at"] }) => {
          let made: StandInTable | undefined;
          context.queue.push(() => {
            made = { id: id(), ...range.area() };
            sheet().tables.push(made);
          });
          return tableOf(context, sheet, () => {
            if (made === undefined) throw new Error("the table was read before it was made");
            return made;
          });
        },
      },
    ),
  });
  const none = { isNullObject: true, load: () => undefined };

  const Excel = {
    run: async (work: (context: unknown) => Promise<unknown>) => {
      const queue: (() => void)[] = [];
      const context: Context = {
        queue,
        sync: async () => {
          await Promise.resolve();
          for (const step of queue.splice(0)) step();
        },
      };
      const partOf = (part: string) =>
        loadable(
          context,
          { id: () => part },
          {
            isNullObject: false,
            getXml: () => {
              const answer = { value: "" };
              queue.push(() => {
                answer.value = book.parts[part] ?? "";
              });
              return answer;
            },
            setXml: (xml: string) => {
              queue.push(() => {
                book.parts[part] = xml;
              });
            },
          },
        );
      const result = await work({
        sync: context.sync,
        workbook: {
          worksheets: {
            add: () => {
              const made: StandInSheet = { cells: [], tables: [] };
              queue.push(() => {
                book.sheets.push(made);
              });
              return sheetOf(context, () => made);
            },
            getActiveWorksheet: () =>
              sheetOf(context, () => {
                const active = book.sheets[book.active];
                if (active === undefined) throw new Error("no sheet is open");
                return active;
              }),
          },
          tables: {
            getItemOrNullObject: (asked: string) => {
              for (const sheet of book.sheets)
                for (const table of sheet.tables)
                  if (table.id === asked)
                    return tableOf(
                      context,
                      () => sheet,
                      () => table,
                    );
              return none;
            },
          },
          customXmlParts: {
            add: (xml: string) => {
              const made = id();
              queue.push(() => {
                book.parts[made] = xml;
              });
              return partOf(made);
            },
            getItemOrNullObject: (part: string) => (part in book.parts ? partOf(part) : none),
          },
          settings: {
            add: (key: string, value: string) => {
              queue.push(() => {
                book.settings[key] = value;
              });
            },
            getItemOrNullObject: (key: string) =>
              key in book.settings
                ? loadable(context, { value: () => book.settings[key] }, { isNullObject: false })
                : none,
          },
        },
      });
      await context.sync();
      return result;
    },
  };

  type Handler = (event: object) => void;
  const Office = {
    onReady: () => Promise.resolve({ host: "Excel", platform: "OfficeOnline" }),
    AsyncResultStatus: { Succeeded: "succeeded", Failed: "failed" },
    EventType: {
      DialogMessageReceived: "dialogMessageReceived",
      DialogEventReceived: "dialogEventReceived",
      DialogParentMessageReceived: "dialogParentMessageReceived",
    },
    context: {
      requirements: { isSetSupported: () => true },
      ui: {
        displayDialogAsync: (url: string, _options: object, done: (result: object) => void) => {
          const child = window.open(url, "_blank", "popup,width=500,height=700");
          if (child === null) {
            done({ status: "failed" });
            return;
          }
          done({
            status: "succeeded",
            value: {
              close: () => {
                child.close();
              },
              messageChild: (message: string) => {
                child.postMessage({ message }, window.location.origin);
              },
              addEventHandler: (type: string, handler: Handler) => {
                if (type !== "dialogMessageReceived") return;
                window.addEventListener("message", ({ source, origin, data }) => {
                  if (source === child && origin === window.location.origin)
                    handler({ ...(data as object), origin });
                });
              },
            },
          });
        },
        addHandlerAsync: (_type: string, handler: Handler, done?: () => void) => {
          window.addEventListener("message", ({ origin, data }) => {
            if (origin === window.location.origin) handler({ ...(data as object), origin });
          });
          done?.();
        },
        messageParent: (message: string) => {
          (window.opener as Window | null)?.postMessage({ message }, window.location.origin);
        },
      },
    },
  };
  Object.assign(globalThis, { Excel, Office, horizonWorkbook: book });
}
