package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"io"
	"os"
	"time"

	"go.mau.fi/whatsmeow"
)

const maxMedia = 64 << 20

// Whatsmeow authenticates and decrypts in place. Never expose the sink before it succeeds.
type sink struct {
	data  []byte
	pos   int64
	limit int64
}

type fileInfo int64

func (s fileInfo) Size() int64             { return int64(s) }
func (s fileInfo) Name() string            { return "" }
func (s fileInfo) Mode() os.FileMode       { return 0600 }
func (s fileInfo) ModTime() time.Time      { return time.Time{} }
func (s fileInfo) IsDir() bool             { return false }
func (s fileInfo) Sys() any                { return nil }
func (s *sink) Stat() (os.FileInfo, error) { return fileInfo(len(s.data)), nil }
func (s *sink) Truncate(n int64) error {
	if n < 0 || n > int64(len(s.data)) {
		return invalid
	}
	s.data = s.data[:n]
	return nil
}
func (s *sink) Seek(n int64, whence int) (int64, error) {
	r := bytes.NewReader(s.data)
	_, _ = r.Seek(s.pos, io.SeekStart)
	pos, err := r.Seek(n, whence)
	if err != nil || pos > s.limit {
		return 0, invalid
	}
	s.pos = pos
	return pos, nil
}
func (s *sink) ReadAt(p []byte, off int64) (int, error) {
	return bytes.NewReader(s.data).ReadAt(p, off)
}
func (s *sink) Read(p []byte) (int, error) {
	n, err := s.ReadAt(p, s.pos)
	s.pos += int64(n)
	return n, err
}
func (s *sink) WriteAt(p []byte, off int64) (int, error) {
	if off < 0 || off > int64(len(s.data)) || int64(len(p)) > s.limit-off {
		return 0, invalid
	}
	end := off + int64(len(p))
	if end > int64(cap(s.data)) {
		buf := make([]byte, end, min(s.limit, max(end, int64(cap(s.data))*2)))
		copy(buf, s.data)
		s.data = buf
	} else if end > int64(len(s.data)) {
		s.data = s.data[:end]
	}
	return copy(s.data[off:], p), nil
}
func (s *sink) Write(p []byte) (int, error) {
	n, err := s.WriteAt(p, s.pos)
	s.pos += int64(n)
	return n, err
}

type mediaRef struct {
	Account, Chat, Path  string
	Key, Hash, Encrypted []byte
	Type                 whatsmeow.MediaType
	Size                 uint64
}

func (r mediaRef) GetDirectPath() string             { return r.Path }
func (r mediaRef) GetMediaKey() []byte               { return r.Key }
func (r mediaRef) GetFileSHA256() []byte             { return r.Hash }
func (r mediaRef) GetFileEncSHA256() []byte          { return r.Encrypted }
func (r mediaRef) GetMediaType() whatsmeow.MediaType { return r.Type }
func validMedia(m whatsmeow.DownloadableMessage) bool {
	path := m.GetDirectPath()
	return len(path) > 1 && len(path) <= 3072 && path[0] == '/' && path[1] != '/' && len(m.GetMediaKey()) == 32 && len(m.GetFileSHA256()) == 32 && len(m.GetFileEncSHA256()) == 32 && !bytes.Equal(m.GetFileSHA256(), m.GetFileEncSHA256())
}

type attachment interface {
	whatsmeow.DownloadableMessage
	GetFileLength() uint64
	GetMimetype() string
}

func describe(account, chat, name string, m attachment) map[string]any {
	if !validMedia(m) || len(name) > 255 {
		return nil
	}
	ref := mediaRef{account, chat, m.GetDirectPath(), m.GetMediaKey(), m.GetFileSHA256(), m.GetFileEncSHA256(), whatsmeow.GetMediaType(m), m.GetFileLength()}
	raw, _ := json.Marshal(ref)
	return map[string]any{"ref": base64.RawStdEncoding.EncodeToString(raw), "media_type": "application/octet-stream", "size": ref.Size, "filename": name, "digest": hex.EncodeToString(ref.Hash)}
}

type transfer struct {
	ref    string
	offset int
	result chan []byte
	data   []byte
}

func (b *bridge) fetch(q query) error {
	s := b.stream
	// Self chat remains excluded from history and general conversation access.
	self := q.ChatType == "self" && b.mode == "personal" && b.scope != nil && b.scope.Owner == b.account && q.Chat == b.account && q.Account == b.account
	if (!self && !b.allows(b.current, q.Account, q.ChatType, q.Chat)) || q.Offset < 0 {
		return invalid
	}
	raw, err := base64.RawStdEncoding.DecodeString(q.Ref)
	var ref mediaRef
	if err != nil || decode(raw, &ref) != nil || !validMedia(ref) || ref.Size > maxMedia || ref.Chat != q.Chat || ref.Account != b.account {
		return invalid
	}
	if s.file == nil {
		if q.Offset != 0 {
			return invalid
		}
		ch := make(chan []byte, 1)
		s.file = &transfer{ref: q.Ref, result: ch}
		go func() {
			ctx, cancel := context.WithTimeout(s.ctx, 60*time.Second)
			defer cancel()
			f := &sink{limit: maxMedia + 26}
			if ref.Size > 0 {
				f.data = make([]byte, 0, ref.Size+26)
			}
			if s.client.DownloadToFile(ctx, ref, f) != nil || len(f.data) > maxMedia || ref.Size != 0 && uint64(len(f.data)) != ref.Size {
				ch <- nil
				return
			}
			ch <- f.data
		}()
	}
	t := s.file
	if t.ref != q.Ref || t.offset != q.Offset {
		return invalid
	}
	if t.data == nil {
		select {
		case t.data = <-t.result:
			if len(t.data) == 0 {
				s.file = nil
				return b.write(map[string]any{"kind": "idle"})
			}
		default:
			return b.write(map[string]any{"kind": "idle", "busy": true})
		}
	}
	end := min(len(t.data), t.offset+256*1024)
	chunk := t.data[t.offset:end]
	t.offset = end
	if end == len(t.data) {
		s.file = nil
	}
	return b.write(map[string]any{"kind": "media", "account": q.Account, "chat": q.Chat, "chat_type": q.ChatType, "ref": q.Ref, "chunk": chunk, "byte_count": len(chunk), "end": s.file == nil})
}
