import { assert, expect, test, vi } from "vite-plus/test";
import { createMessageFetcher } from "./fetcher.ts";
import type { Client } from "../../client.ts";
import { TalkMessage } from "../message/mod.ts";

// Message ids are 64-bit values; parseInt silently rounds them beyond
// 2^53, corrupting the pagination cursor. Also, an empty page (end of
// history) previously crashed on `messages.at(-1)!`.
test("fetch uses a lossless bigint cursor and tolerates empty pages", async () => {
	const requests: unknown[] = [];
	const client = {
		base: {
			talk: {
				async getMessageBoxes() {
					return {
						messageBoxes: [
							{
								id: "c-chat",
								lastDeliveredMessageId: {
									deliveredTime: 100,
									messageId: 9007199254740993n,
								},
							},
						],
					};
				},
				async getPreviousMessagesV2WithRequest({
					request,
				}: {
					request: { endMessageId: { messageId: bigint | number } };
				}) {
					requests.push(request.endMessageId.messageId);
					if (requests.length === 1) {
						return [
							{
								id: "9007199254740993", // 2^53 + 1
								deliveredTime: 100,
								contentType: "NONE",
								contentMetadata: {},
								text: "hi",
							},
						];
					}
					return [];
				},
			},
		},
	} as never as Client;

	const chat = { mid: "c-chat" } as never;
	const fetcher = await createMessageFetcher(client, chat);

	const page1 = await fetcher.fetch(10);
	assert.deepEqual(page1.length, 1);

	const page2 = await fetcher.fetch(10);
	assert.deepEqual(page2.length, 0);

	assert.deepEqual(requests[0], 9007199254740993n);
	assert.deepEqual(requests[1], 9007199254740993n);
});

test("fetch retries the same page if converting a message rejects", async () => {
	const initial = { messageId: 100n, deliveredTime: 100 };
	const next = { messageId: 90n, deliveredTime: 90 };
	const requests: (typeof initial)[] = [];
	const rawMessage = (id: string, deliveredTime: number) => ({
		id,
		deliveredTime,
		contentType: "NONE",
		contentMetadata: {},
		text: "hello",
	});
	const client = {
		base: {
			talk: {
				async getMessageBoxes() {
					return {
						messageBoxes: [{ id: "c-chat", lastDeliveredMessageId: initial }],
					};
				},
				async getPreviousMessagesV2WithRequest({
					request,
				}: {
					request: { endMessageId: typeof initial };
				}) {
					requests.push(request.endMessageId);
					return request.endMessageId.messageId === initial.messageId
						? [rawMessage("95", 95), rawMessage("90", 90)]
						: [rawMessage("85", 85)];
				},
			},
		},
	} as never as Client;

	const fetcher = await createMessageFetcher(client, { mid: "c-chat" } as never);
	const convert = vi.spyOn(TalkMessage, "fromRawTalk");
	convert.mockRejectedValueOnce(new Error("Temporary message conversion failure"));
	try {
		await expect(fetcher.fetch(2)).rejects.toThrow("Temporary message conversion failure");
	} finally {
		convert.mockRestore();
	}
	assert.deepEqual(
		(await fetcher.fetch(2)).map((message) => message.raw.id),
		["95", "90"],
	);
	assert.deepEqual(
		(await fetcher.fetch(2)).map((message) => message.raw.id),
		["85"],
	);
	assert.deepEqual(requests, [initial, initial, next]);
});

test("fetch moves past a page whose conversion keeps failing", async () => {
	const initial = { messageId: 100n, deliveredTime: 100 };
	const requests: bigint[] = [];
	const rawMessage = (id: string, deliveredTime: number) => ({
		id,
		deliveredTime,
		contentType: "NONE",
		contentMetadata: {},
		text: "hello",
	});
	const client = {
		base: {
			talk: {
				async getMessageBoxes() {
					return {
						messageBoxes: [{ id: "c-chat", lastDeliveredMessageId: initial }],
					};
				},
				async getPreviousMessagesV2WithRequest({
					request,
				}: {
					request: { endMessageId: typeof initial };
				}) {
					requests.push(request.endMessageId.messageId);
					return request.endMessageId.messageId === initial.messageId
						? [rawMessage("95", 95), rawMessage("90", 90)]
						: [rawMessage("85", 85)];
				},
			},
		},
	} as never as Client;

	const fetcher = await createMessageFetcher(client, { mid: "c-chat" } as never);
	const real = TalkMessage.fromRawTalk.bind(TalkMessage);
	const convert = vi
		.spyOn(TalkMessage, "fromRawTalk")
		.mockImplementation((raw, c) =>
			raw.id === "90" ? Promise.reject(new Error("no E2EE key")) : real(raw, c),
		);
	try {
		await expect(fetcher.fetch(2)).rejects.toThrow("no E2EE key");
		const page = await fetcher.fetch(2);
		assert.deepEqual(
			page.map((message) => message.raw.id),
			["95", "90"],
		);
		assert.instanceOf(page[1], TalkMessage);
		assert.deepEqual(
			(await fetcher.fetch(2)).map((message) => message.raw.id),
			["85"],
		);
	} finally {
		convert.mockRestore();
	}
	assert.deepEqual(requests, [100n, 100n, 90n]);
});
