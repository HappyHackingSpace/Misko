// Package catalog reads calibration needs from the hardcoded paradigm catalog.
package catalog

import (
	"fmt"
	"github.com/HappyHackingSpace/Misko/backend/internal/calibration/domain"
	paradigms "github.com/HappyHackingSpace/Misko/backend/internal/paradigms/domain"
)

type Catalog struct{}

func New() Catalog { return Catalog{} }

func (Catalog) Requirement(key string, version int, parameters map[string]float64) (domain.Requirement, error) {
	needs, err := paradigms.CalibrationRequirement(key, version, parameters)
	if err != nil {
		return domain.Requirement{}, fmt.Errorf("calibration requirement of %s v%d: %w", key, version, err)
	}
	req := domain.Requirement{Required: needs.Required, ToleranceCm: needs.ToleranceCm}
	if !needs.Required {
		return req, nil
	}
	p, err := paradigms.Version(key, version)
	if err != nil {
		return domain.Requirement{}, fmt.Errorf("zones of %s v%d: %w", key, version, err)
	}
	for _, z := range p.Zones {
		if z.Calibrated {
			req.Zones = append(req.Zones, domain.ZoneRequirement{Key: z.Key, Required: z.Required, PerRecording: z.PerRecording})
		}
	}
	if needs.Bounds != nil {
		req.Bounds = &domain.Bounds{MinX: needs.Bounds.MinX, MinY: needs.Bounds.MinY, MaxX: needs.Bounds.MaxX, MaxY: needs.Bounds.MaxY}
	}
	return req, nil
}
