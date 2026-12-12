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
class BeatClock
{
public:
	// Posodobi uro (najvec enkrat na frame hosta) in vrne trenutni polozaj v beatih.
	// nowSec: monotoni cas v sekundah; hostSeen: ali je host kdaj poklical SetBeatInfo.
	static double Update( double nowSec, float bpm, float barPhase, bool hostSeen );
	static float SanitizeBpm( float bpm );
	// Samo za teste: zacetno stanje
	static void ResetForTests();
};

}// namespace lpm
