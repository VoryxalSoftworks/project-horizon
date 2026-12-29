import type { MessageDescriptor } from "react-intl";

/** An id of the app's own catalogue: each app tells react-intl its ids (`FormatjsIntl.Message`), and is checked for them. */
export type MessageId = NonNullable<MessageDescriptor["id"]>;
