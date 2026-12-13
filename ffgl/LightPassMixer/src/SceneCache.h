#pragma once
// Deljen predpomnilnik scen: isti .lpack je v VRAM samo enkrat, ne glede na to,
// koliko klipov (instanc plugina) ga uporablja. Kljuc je pot + OpenGL share group,
// zato instance v nedeljenih kontekstih dobijo vsaka svojo teksturo (varno).
// Stetje referenc: zadnja instanca, ki sceno spusti, sprosti teksturo.
// Vsi klici so iz GL niti (InitGL/ProcessOpenGL/DeInitGL).

#include <FFGLSDK.h>

#include <atomic>
#include <chrono>
#include <cstdint>
#include <mutex>
#include <string>
#include <vector>

#include "LpackFile.h"

namespace lpm
{
struct SharedScene
{
	std::string path;
	uint64_t sig     = 0;// podpis datoteke (cas spremembe, velikost, inode): nov izvoz = nova scena
	void* shareGroup = nullptr;
	int refs         = 0;

	GLuint tex   = 0;
	int width    = 0;
	int height   = 0;
	int layers   = 0;
	std::atomic< int > uploaded{ 0 };// koliko slojev je ze v celoti na GPU (samo ti se risejo)
	std::atomic< int > uploadedChunks{ 0 };// koliko kosov (pasov) je na GPU; pise samo Pump pod uploadMutex
	bool banded = false;// sloj ima vec kot 8 MiB (npr. 1920x1200, 2K DCI, 4K): nalaganje po pasovih
	// Skupen proracun nalaganja na frame za vse instance te scene (samo Pump pod uploadMutex)
	std::chrono::steady_clock::time_point budgetStart;
	double budgetSpentMs = 0.0;
	std::vector< LpackGroup > groups;

	LpackFile file;
	std::mutex uploadMutex;

	// Meje (morajo se ujemati s pluginom, preverja static_assert)
	static const int kMaxLayers = 64;
	static const int kMaxGroups = 8;

	bool Ready() const { return uploaded == layers; }
	// Branje z diska ni uspelo, preden je bila scena v celoti na GPU
	bool Failed() const { return uploaded != layers && file.Failed(); }
};

class SceneCache
{
public:
	// Vrne deljeno sceno (nalozi glavo in zacne nalaganje, ce je se ni) ali nullptr ob napaki.
	static SharedScene* Acquire( const std::string& path, int maxLayers, std::string& error );
	// Spusti referenco; ob zadnji sprosti GPU teksturo in datoteko.
	static void Release( SharedScene* scene );
	// Podpis datoteke na disku (0, ce je ni). Hladno: en stat().
	static uint64_t FileSignature( const std::string& path );
	// Poslje en kos (cel sloj do 8 MiB, npr. 1080p) ali vec pasov po 8 MB v ~4 ms na frame (vecji sloji; proracun si
	// delijo vse instance scene), ce so ze v pomnilniku.
	// Vrne true, ko je scena v celoti nalozena.
	static bool Pump( SharedScene* scene );
};

}// namespace lpm
