#pragma once
// Branje paketa .lpack (format opisan v blender/export_pack.py).
//
// Delovna nit bere sloje po pasovih (kosih) s pread v 2 ali 4 izmenicne medpomnilnike (da GL nit
// ne caka na disk), GL nit pa vsak prebran kos poslje v teksturo in medpomnilnik sprosti za
// naslednjega. Kos je cel sloj, ce ima najvec kBandBytes (8 MiB, npr. 1080p), sicer pas zaporednih vrstic
// (4K: cetrtina sloja). Tako je na frame najvec ~8 MB nalaganja (~1.5-3 ms). Vecji klic
// glTexSubImage3D (4K sloj, 33 MB) Applov GL gonilnik poslje prek lastnega vmesnega bazena, ki
// ostane zaseden: 4K scena je s celimi sloji porabila ~150 MB (60 fps) do ~280 MB (hitri frame-i)
// pomnilnika vec kot s pasovi (izmerjeno 13. 12. 2026, M3 Pro, lpm_harness loadbench / bench).
// Brez mmap: napaka diska (odklopljen disk, prekinjen omrezni pogon) je napaka nalaganja,
// ne signal SIGBUS, ki bi ustavil Areno. Po nalaganju medpomnilnika sprostimo, zato plugin
// v RAM ne drzi kopije passov (med nalaganjem 2 cela sloja do 8 MiB oziroma 4 pasovi, skupaj
// najvec 32 MB, pri vecjih).

#include <atomic>
#include <cstddef>
#include <string>
#include <thread>
#include <vector>

namespace lpm
{
struct LpackGroup
{
	int first = 0;
	int count = 0;
	std::string name;
};

struct LpackInfo
{
	int width         = 0;
	int height        = 0;
	size_t dataOffset = 0;
	size_t layerBytes = 0;
	std::vector< std::string > layers;
	std::vector< LpackGroup > groups;
};

class LpackFile
{
public:
	LpackFile() = default;
	LpackFile( const LpackFile& ) = delete;
	LpackFile& operator=( const LpackFile& ) = delete;
	~LpackFile();

	// Prebere glavo, preveri velikost datoteke in zazene nit za branje.
	bool Open( const std::string& path, int maxLayers, std::string& error );
	// Ustavi nit, zapre datoteko in sprosti medpomnilnika. Varno klicati veckrat.
	void Close();

	// Najvec bajtov enega kosa (pasu vrstic). 8 MiB: 1080p sloj (8.3 MB) je se en kos, kot prej.
	static const size_t kBandBytes = (size_t)8 << 20;

	bool IsOpen() const { return fd >= 0; }
	const LpackInfo& Info() const { return info; }
	// Razdelitev slojev na kose: kos c je pas BandRows() vrstic sloja c / BandsPerLayer(),
	// od vrstice ( c % BandsPerLayer() ) * BandRows() (zadnji pas sloja je lahko krajsi)
	int BandRows() const { return bandRows; }
	int BandsPerLayer() const { return bandsPerLayer; }
	// Stevilo prebranih kosov (jih lahko posljemo na GPU brez cakanja na disk)
	int ChunksReady() const { return ready.load( std::memory_order_acquire ); }
	// Branje ni uspelo (napaka diska ali datoteka se je med nalaganjem skrajsala)
	bool Failed() const { return failed.load( std::memory_order_acquire ); }
	// Podatki kosa: veljavni samo za prebran kos, dokler ga ne sprostimo z Consumed
	const void* ChunkData( int chunk ) const;
	// GL nit je poslala prvih n kosov: njihova medpomnilnika sta prosta
	void Consumed( int n ) { consumed.store( n, std::memory_order_release ); }

private:
	void Prefetch();

	static const int kMaxSlots = 4;
	int slotCount = 2;// 2 cela sloja (do 8 MiB, kot prej) ali 4 pasovi (vec pasov na frame, SceneCache::Pump)
	int fd        = -1;
	LpackInfo info;
	int bandRows      = 0;
	int bandsPerLayer = 0;
	std::vector< char > slots[ kMaxSlots ];
	std::thread worker;
	std::atomic< bool > cancel{ false };
	std::atomic< bool > failed{ false };
	std::atomic< int > ready{ 0 };
	std::atomic< int > consumed{ 0 };
};

}// namespace lpm
