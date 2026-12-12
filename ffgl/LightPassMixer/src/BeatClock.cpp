#include "BeatClock.h"

#include <cmath>

namespace lpm
{
namespace
{
struct ClockState
{
	bool initialised   = false;
	double lastUpdate  = 0.0;
	float lastBpm      = 0.0f;
	float lastBarPhase = -1.0f;
	double beats       = 0.0;
	double barCount    = 0.0;
	double stillFor    = 0.0;
	bool live          = false;
	double lastHost    = -1.0e9;// cas zadnje posodobitve z informacijo hosta
};
ClockState g_clock;
}// namespace

float BeatClock::SanitizeBpm( float bpm )
{
	if( !std::isfinite( bpm ) || bpm <= 0.0f )
		return 120.0f;
	return bpm < 1.0f ? 1.0f : ( bpm > 999.0f ? 999.0f : bpm );
}

void BeatClock::ResetForTests()
{
	g_clock = ClockState();
}

// PERF-HOT-BEGIN
double BeatClock::Update( double nowSec, float bpm, float barPhase, bool hostSeen )
{
	ClockState& c = g_clock;
	// Instanca brez informacije hosta (npr. ravno ustvarjena, se pred prvim SetBeatInfo) ne sme
	// izklopiti sinhronizacije ostalim: dokler kdo drug uro posodablja s fazo hosta, jo samo bere.
	if( !hostSeen && c.initialised && nowSec >= c.lastHost && nowSec - c.lastHost < 0.5 )
		return c.beats;
	// Ves pretekli cas (tudi zastoj Arene), da ura v prostem teku ostane na tempu; omejitev
	// 10 s samo proti nesmiselnim skokom (npr. spanje racunalnika)
	double dt     = c.initialised ? nowSec - c.lastUpdate : 0.0;
	dt            = dt < 0.0 ? 0.0 : ( dt > 10.0 ? 10.0 : dt );
	// Druga instanca v istem frame-u: enake vrednosti hosta, ura je ze posodobljena
	if( c.initialised && dt < 0.0005 && bpm == c.lastBpm && barPhase == c.lastBarPhase )
		return c.beats;
	c.initialised = true;
	c.lastUpdate  = nowSec;
	c.lastBpm     = bpm;
	if( hostSeen )
		c.lastHost = nowSec;

	const float safeBpm = SanitizeBpm( bpm );
	const bool phaseOk  = hostSeen && std::isfinite( barPhase ) && barPhase >= 0.0f && barPhase <= 1.0f;
	if( phaseOk && c.lastBarPhase >= 0.0f && std::fabs( barPhase - c.lastBarPhase ) > 1e-6f )
	{
		c.live     = true;
		c.stillFor = 0.0;
	}
	else
	{
		// Mirujoca faza cez 1 s: pri vsakem tempu nad 15 BPM bi se premaknila
		c.stillFor += dt;
		if( c.stillFor > 1.0 || !phaseOk )
			c.live = false;
	}

	if( c.live )
	{
		// preskok nazaj za vec kot pol takta = nov takt (wrap)
		if( barPhase < c.lastBarPhase - 0.5f )
			c.barCount += 1.0;
		c.beats = ( c.barCount + (double)barPhase ) * 4.0;
	}
	else
	{
		c.beats += dt * (double)safeBpm / 60.0;
		// ko se faza spet premakne, nadaljujemo iz istega takta
		c.barCount = std::floor( c.beats / 4.0 );
	}
	c.lastBarPhase = phaseOk ? barPhase : -1.0f;
	return c.beats;
}
// PERF-HOT-END

}// namespace lpm
