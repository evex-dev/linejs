import type { Client } from "../../client.ts";
import type { Chat } from "./mod.ts";
import type * as line from "@evex-dev/linejs-types";
import { TalkMessage } from "../message/mod.ts";

export interface MessageFetcher {
	fetch: (limit: number) => Promise<TalkMessage[]>;
}
export const createMessageFetcher = async (client: Client, chat: Chat) => {
	const boxes = await client.base.talk.getMessageBoxes({
		messageBoxListRequest: {},
	});
	const box = boxes.messageBoxes.find((box) => box.id === chat.mid);
	if (!box) {
		throw new Error("Message box not found.");
	}

	let lastMessageId: line.MessageBoxV2MessageId = box.lastDeliveredMessageId;
	let failedCursor: line.MessageBoxV2MessageId | undefined;
	return {
		async fetch(limit: number) {
			const messages = await client.base.talk.getPreviousMessagesV2WithRequest({
				request: {
					messageBoxId: box.id,
					endMessageId: lastMessageId,
					messagesCount: limit,
				},
			});
			if (!messages.length) {
				return [];
			}
			const lastMessage = messages.at(-1)!;
			// Message ids are 64-bit values far beyond Number.MAX_SAFE_INTEGER;
			// parseInt silently rounds them and corrupts the pagination cursor.
			const nextMessageId = {
				deliveredTime: lastMessage.deliveredTime,
				messageId: BigInt(lastMessage.id),
			};

			const results = await Promise.allSettled(
				messages.map((message) => TalkMessage.fromRawTalk(message, client)),
			);
			const failure = results.find((result) => result.status === "rejected");
			// Throw once so the caller can retry a transient failure without skipping the page.
			if (failure && failedCursor !== lastMessageId) {
				failedCursor = lastMessageId;
				throw failure.reason;
			}
			// Failed again (e.g. a missing E2EE key): return those messages undecrypted
			// so that older history stays reachable.
			const page = results.map((result, i) =>
				result.status === "fulfilled"
					? result.value
					: new TalkMessage({ client, raw: messages[i] }),
			);
			lastMessageId = nextMessageId;
			return page;
		},
	};
};
