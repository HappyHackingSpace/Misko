// Package catalog reads what a paradigm version requires before an animal
// can be analysed from the hardcoded paradigm catalog.
package catalog

import (
	"fmt"
	"slices"
	"strconv"

	paradigms "github.com/HappyHackingSpace/Misko/backend/internal/paradigms/domain"
	"github.com/HappyHackingSpace/Misko/backend/internal/subjectanalysis/domain"
)

type Catalog struct{}

func New() Catalog { return Catalog{} }

// Requirement tells whether the version needs a calibration and which
// calibrated zones it must carry.
func (Catalog) Requirement(key string, version int) (domain.Requirement, error) {
	p, err := paradigms.Version(key, version)
	if err != nil {
		return domain.Requirement{}, fmt.Errorf("paradigm %s v%d: %w", key, version, err)
	}
	needs, err := paradigms.CalibrationRequirement(key, version, nil)
	if err != nil {
		return domain.Requirement{}, fmt.Errorf("calibration requirement of %s v%d: %w", key, version, err)
	}
	req := domain.Requirement{CalibrationRequired: needs.Required}
	for _, z := range p.Zones {
		if needs.Required && z.Calibrated && z.Required {
			req.RequiredZones = append(req.RequiredZones, z.Key)
		}
	}
	return req, nil
}

// Calibrated lists every published paradigm version that needs a calibration.
func (Catalog) Calibrated() []string {
	return versions(func(string, int) bool { return true })
}

// Automatic lists the calibrated paradigm versions with no zone drawn by
// hand: the apparatus alone, which a worker can measure, makes their
// calibration complete.
func (Catalog) Automatic() []string {
	return versions(func(key string, version int) bool {
		p, err := paradigms.Version(key, version)
		return err == nil && !slices.ContainsFunc(p.Zones, func(z paradigms.Zone) bool { return z.Calibrated && z.Required })
	})
}

// versions lists the published paradigm versions ("KEY@version") that need a
// calibration and satisfy keep.
func versions(keep func(key string, version int) bool) []string {
	var out []string
	for _, key := range paradigms.Keys() {
		all, err := paradigms.Versions(key)
		if err != nil {
			continue
		}
		for _, v := range all {
			if needs, err := paradigms.CalibrationRequirement(key, v, nil); err == nil && needs.Required && keep(key, v) {
				out = append(out, key+"@"+strconv.Itoa(v))
			}
		}
	}
	return out
}
