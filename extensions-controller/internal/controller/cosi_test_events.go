package controller

import (
	"testing"

	"go.uber.org/zap"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/events"
)

func newTestEventReporter(t *testing.T) *events.EventReporter {
	t.Helper()
	reporter, err := events.NewEventReporter([]events.RecorderOption{
		events.WithLogRecorder(zap.NewNop()),
	})
	if err != nil {
		t.Fatalf("event reporter: %v", err)
	}
	return reporter
}
