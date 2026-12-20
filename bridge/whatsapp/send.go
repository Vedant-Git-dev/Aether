package main

import (
	"strings"
	"unicode/utf8"

	"go.mau.fi/whatsmeow/types"
)

const externalSends = false

type sendRequest struct {
	ownerRequest
	Account, Chat, Participant, Digest string
	ChatType                           string `json:"chat_type"`
}

func (b *bridge) external(f frame, client sender) error {
	var q sendRequest
	if b.stream == nil || f.ID <= b.current.ID || decode(f.Payload, &q) != nil || !ownerID.MatchString(q.Operation) || !b.matches(f.header) {
		return invalid
	}
	if q.Kind == "discard_file" {
		b.current = f.header
		if u := b.stream.upload; u != nil && u.chat != "" && u.operation == q.Operation {
			b.stream.upload = nil
		}
		return b.write(map[string]any{"kind": "receipt", "operation": q.Operation, "message_id": nil, "outcome": "accepted"})
	}
	if !b.allows(f.header, q.Account, q.ChatType, q.Chat) || q.Chat == b.scope.Owner {
		return invalid
	}
	to, err := types.ParseJID(q.Chat)
	if err != nil {
		return invalid
	}
	b.current = f.header
	receipt := func(outcome string, id any) error {
		return b.write(map[string]any{"kind": "receipt", "operation": q.Operation, "message_id": id, "outcome": outcome})
	}
	if q.Kind == "send_file" {
		if q.Offset != 0 && (b.stream.upload == nil || b.stream.upload.chat != q.Chat) {
			return invalid
		}
		if b.stream.stage(q.ownerRequest) != nil {
			return invalid
		}
		b.stream.upload.chat = q.Chat
		return receipt("accepted", nil)
	}
	if q.Kind != "send" || len(q.Chunk) != 0 || q.Offset != 0 || q.Size != 0 || utf8.RuneCountInString(q.Text) > 32000 ||
		(q.ReplyID == "") != (q.Participant == "") || len(q.ReplyID) > 512 {
		return invalid
	}
	if q.ReplyID != "" && ((!phoneJID.MatchString(q.Participant) && !lidJID.MatchString(q.Participant)) ||
		(q.ChatType == "direct" && q.Participant != q.Chat && q.Participant != q.Account)) {
		return invalid
	}
	if q.Filename == "" {
		if q.Digest != "" || q.MediaType != "" || strings.TrimSpace(q.Text) == "" {
			return invalid
		}
	} else if len(q.Digest) != 64 || utf8.RuneCountInString(q.Text) > 1024 || strings.ContainsAny(q.Filename, "/\\\r\n") {
		return invalid
	}
	return b.submit(client, to, q.ownerRequest, q.Participant, q.Chat, q.Digest, receipt)
}
