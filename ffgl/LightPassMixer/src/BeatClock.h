#pragma once
// Skupna ura za vse instance plugina v procesu (Arena): vsi klipi in looki so zaklenjeni
// na isto fazo, zato chase ob menjavi looka ne skoci.
//
// Vir je Arenin SetBeatInfo(bpm, barPhase). barPhase zaupamo sele, ko ga vidimo premikati
// (po vzoru BarPhaseTracker iz Datamosh); ce miruje vec kot 1 s (ustavljen transport ali
// host ga ne posilja), stejemo cas iz BPM. BPM je preverjen (NaN/0 -> 120, meje 1..999).
// Takt ima 4 beate (Arena).
//
// Klice se iz GL niti (ProcessOpenGL); vse instance tecejo v isti niti, zato brez zaklepanja.

namespace lpm
{
// Nacin ure (za log): ali FX res sledijo Areni ali tecejo prosto po BPM (in zakaj)
enum ClockMode : int
{
	CLOCK_LIVE = 0,     // sledi barPhase hosta
	CLOCK_PHASE_FROZEN, // veljavna faza hosta miruje (ustavljen transport?): prosti tek po BPM hosta
	CLOCK_PHASE_INVALID,// host poslje neveljavno fazo (NaN ali izven 0..1): prosti tek po BPM hosta
	CLOCK_NO_HOST,      // nobena instanca, ki risa, ne dobi SetBeatInfo (nikoli, odstranjena ali bypassana):
	                    // prosti tek po zadnjem veljavnem BPM hosta, ce ga je kdaj poslal, sicer po BPM instance
	CLOCK_BAD_BPM,      // host je poslal neveljaven BPM: prosti tek po zadnjem veljavnem BPM hosta,
	                    // ce ga je kdaj poslal, sicer po popravljenem BPM (120 ali meja 1..999)
	CLOCK_MODE_COUNT
};

class BeatClock
{
public:
	// Posodobi uro (najvec enkrat na frame hosta) in vrne trenutni polozaj v beatih.
	// nowSec: monotoni cas v sekundah; hostSeen: ali je host kdaj poklical SetBeatInfo.
	static double Update( double nowSec, float bpm, float barPhase, bool hostSeen );
	static float SanitizeBpm( float bpm );
	// Vrne nov nacin ure enkrat na spremembo (za vse instance v procesu skupaj), sicer -1.
	// LIVE takoj, nacine prostega teka sele, ko trajajo 1 s (ob zagonu je ura en frame prosta).
	// bpmOut: BPM prostega teka, rawBpmOut / rawPhaseOut: BPM in faza, kot ju je poslal host
	// (pri CLOCK_NO_HOST je rawBpmOut zadnji veljaven BPM hosta, 0 = host ga se ni poslal).
	static int TakeModeChange( double nowSec, float& bpmOut, float& rawBpmOut, float& rawPhaseOut );
	// Samo za teste: zacetno stanje
	static void ResetForTests();
};

}// namespace lpm
