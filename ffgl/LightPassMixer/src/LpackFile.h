#pragma once
// Branje paketa .lpack (format opisan v blender/export_pack.py).
//
// Delovna nit bere sloje s pread v dva izmenicna medpomnilnika (da GL nit ne caka na disk),
// GL nit pa vsak prebran sloj poslje v teksturo in medpomnilnik sprosti za naslednjega.
// Brez mmap: napaka diska (odklopljen disk, prekinjen omrezni pogon) je napaka nalaganja,
// ne signal SIGBUS, ki bi ustavil Areno. Po nalaganju medpomnilnika sprostimo, zato plugin
// v RAM ne drzi kopije passov (najvec 2 sloja med nalaganjem).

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

	bool IsOpen() const { return fd >= 0; }
	const LpackInfo& Info() const { return info; }
	// Stevilo prebranih slojev (jih lahko posljemo na GPU brez cakanja na disk)
	int LayersReady() const { return ready.load( std::memory_order_acquire ); }
	// Branje ni uspelo (napaka diska ali datoteka se je med nalaganjem skrajsala)
	bool Failed() const { return failed.load( std::memory_order_acquire ); }
	// Podatki sloja: veljavni samo za prebran sloj, dokler ga ne sprostimo z Consumed
	const void* LayerData( int layer ) const;
	// GL nit je poslala prvih n slojev: njihova medpomnilnika sta prosta
	void Consumed( int n ) { consumed.store( n, std::memory_order_release ); }

private:
	void Prefetch();

	static const int kSlots = 2;
	int fd = -1;
	LpackInfo info;
	std::vector< char > slots[ kSlots ];
	std::thread worker;
	std::atomic< bool > cancel{ false };
	std::atomic< bool > failed{ false };
	std::atomic< int > ready{ 0 };
	std::atomic< int > consumed{ 0 };
};

}// namespace lpm
