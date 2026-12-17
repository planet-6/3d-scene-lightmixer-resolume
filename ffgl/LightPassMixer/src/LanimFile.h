#pragma once
// Branje datoteke .lanim v1 (animiran ostanek poleg nespremenjenega .lpack). Format je opisan v
// blender/anim/lanim_format.py. Uporablja jo samo animirana pot (LoopPlayer); staticen paket je ne odpre.
//
// Open prebere celo datoteko v RAM (stisnjen loop, profil 75 ~2 MB/s, profil 100 ~6,4 MB/s) in preveri vse:
// SHA-256 glave in telesa, glavo, odmike, NAL enote parametrov in slicic, vnose (pravokotniki v atlasu).
// Vezava na paket: CheckLpack primerja velikost, stevilo slojev in imena, VerifyLpackData pa SHA-256
// podatkov .lpack (vsi sloji) z vrednostjo iz glave. Vse hladno, klice se iz delovne niti predvajalnika.

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>

#include "LpackFile.h"

namespace lpm
{
enum LanimKind
{
	LANIM_CORE  = 0,// ostanek krivulje (Y, Cb, Cr)
	LANIM_RATIO = 1,// razmerje odboja zunaj jedra (samo Y)
};

struct LanimEntry
{
	int kind   = LANIM_CORE;
	int ox     = 0;// izvor ploscice v pikslih paketa (od zgoraj)
	int oy     = 0;
	float scale = 1.0f;// piksli ploscice na piksel paketa
	int rx = 0, ry = 0, rw = 0, rh = 0;// pravokotnik v ploscici
	int ax = 0, ay = 0;                // polozaj v atlasu (luma)
	float emax = 0.0f;
	float peak = 0.0f;// core: peak krivulje; ratio: 0
	std::string layer;
};

struct LanimInfo
{
	int frames   = 0;
	int fps      = 0;
	int chroma   = 0;// 420 ali 444
	int atlasW   = 0;
	int atlasH   = 0;
	float deadZone = 1.0f;
	std::string profile;
	int lpackWidth          = 0;
	int lpackHeight         = 0;
	int lpackLayers         = 0;
	uint64_t lpackDataBytes = 0;
	std::string lpackSha256;
	std::vector< LanimEntry > entries;
};

class LanimFile
{
public:
	// Meje (pokvarjena ali tuja datoteka ne sme porabiti pomnilnika ali zrusiti plugina)
	static const size_t kMaxFileBytes = (size_t)512 << 20;
	static const int kMaxEntries      = 128;
	static const int kMaxRectsPerLayer = 16;
	static const int kMaxFrames       = 3600;

	// Prebere in preveri datoteko. false + error ob kakrsni koli napaki.
	bool Open( const std::string& path, std::string& error );
	void Close();
	bool IsOpen() const { return !data.empty(); }
	const LanimInfo& Info() const { return info; }

	// Parametri HEVC (0 = VPS, 1 = SPS, 2 = PPS) in slicice (NAL z 4-bajtno dolzino, big-endian)
	const uint8_t* Param( int i, size_t& bytes ) const;
	const uint8_t* Frame( int i, size_t& bytes ) const;
	size_t CompressedBytes() const { return data.size(); }

	// Ali .lanim ustreza glavi paketa (velikost, stevilo slojev, bajti podatkov, imena slojev vnosov)
	bool CheckLpack( const LpackInfo& lp, std::string& error ) const;
	// SHA-256 podatkov paketa (od data_offset, vsi sloji) proti glavi; bere datoteko po 4 MB (pread).
	// cancel: prekinitev (npr. DeInitGL). Hladno: ~0,1 s na 100 MB.
	bool VerifyLpackData( const std::string& lpackPath, const LpackInfo& lp, const std::atomic< bool >* cancel, std::string& error ) const;

	static std::string Sha256Hex( const uint8_t* p, size_t n );
	static std::string HexDigest( const unsigned char* md );// 32 bajtov SHA-256 -> 64 znakov hex

private:
	bool Parse( std::string& error );

	std::vector< uint8_t > data;
	LanimInfo info;
	size_t headerBytes = 0;
	struct Span
	{
		size_t off  = 0;
		size_t size = 0;
	};
	Span params[ 3 ];
	std::vector< Span > frames;
};

}// namespace lpm
