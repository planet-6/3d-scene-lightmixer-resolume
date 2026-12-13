#include "LpackFile.h"

#include <algorithm>
#include <cerrno>
#include <cstdint>
#include <fcntl.h>
#include <sstream>
#include <sys/stat.h>
#include <unistd.h>

namespace lpm
{
static const size_t kHeaderMax = 4096;
// Najvec VRAM za eno sceno: ta Mac ima 18 GB skupnega pomnilnika za CPU in GPU; vecji paket
// bi med nalaganjem lahko zamrznil racunalnik. 3 GiB = npr. 64 passov v 4K (2 GiB) z rezervo.
static const uint64_t kMaxSceneBytes = 3ull << 30;

LpackFile::~LpackFile()
{
	Close();
}

static bool ParseHeader( const char* text, size_t len, LpackInfo& info, std::string& error )
{
	std::istringstream in( std::string( text, len ) );
	std::string line;
	if( !std::getline( in, line ) || line != "LPK1" )
	{
		error = "not an LPK1 file";
		return false;
	}
	bool ended         = false;
	long declaredLayers = -1, declaredGroups = -1;// "layers N" / "groups N" (neobvezno)
	while( std::getline( in, line ) )
	{
		if( line == "end" )
		{
			ended = true;
			break;
		}
		std::istringstream ls( line );
		std::string key;
		ls >> key;
		if( key == "width" )
			ls >> info.width;
		else if( key == "height" )
			ls >> info.height;
		else if( key == "format" )
		{
			std::string fmt;
			ls >> fmt;
			if( fmt != "rgb9e5" )
			{
				error = "unsupported format " + fmt;
				return false;
			}
		}
		else if( key == "data_offset" )
			ls >> info.dataOffset;
		else if( key == "layer_bytes" )
			ls >> info.layerBytes;
		else if( key == "layer" )
		{
			std::string name;
			ls >> std::ws;
			std::getline( ls, name );
			info.layers.push_back( name );
		}
		else if( key == "group" )
		{
			LpackGroup g;
			ls >> g.first >> g.count >> std::ws;
			std::getline( ls, g.name );
			info.groups.push_back( g );
		}
		else if( key == "layers" )
			ls >> declaredLayers;
		else if( key == "groups" )
			ls >> declaredGroups;
	}
	if( !ended )
	{
		error = "header without end";
		return false;
	}
	// Navedeno stevilo se mora ujemati s seznamom: sicer bi tiho manjkali passi ali skupine
	if( ( declaredLayers >= 0 && declaredLayers != (long)info.layers.size() ) || ( declaredGroups >= 0 && declaredGroups != (long)info.groups.size() ) )
	{
		error = "header lists " + std::to_string( info.layers.size() ) + " layers / " + std::to_string( info.groups.size() ) + " groups but declares " +
				std::to_string( declaredLayers ) + " / " + std::to_string( declaredGroups );
		return false;
	}
	if( info.width <= 0 || info.height <= 0 || info.width > 8192 || info.height > 8192 )
	{
		error = "bad resolution";
		return false;
	}
	if( info.layerBytes != (size_t)info.width * (size_t)info.height * 4 || info.dataOffset < kHeaderMax )
	{
		error = "bad layer size or data offset";
		return false;
	}
	// Vsak sloj sme biti v najvec eni skupini: plugin ima en vnos na pass (najvec kMaxLayers),
	// prekrivajoce se skupine bi ga prepisale. Meje racunamo v 64 bitih (brez preliva).
	std::vector< bool > used( info.layers.size(), false );
	for( const LpackGroup& g : info.groups )
	{
		const int64_t first = g.first, end = (int64_t)g.first + (int64_t)g.count;
		if( first < 0 || g.count < 1 || end > (int64_t)info.layers.size() )
		{
			error = "group out of range: " + g.name;
			return false;
		}
		for( int64_t l = first; l < end; ++l )
		{
			if( used[ (size_t)l ] )
			{
				error = "groups overlap: " + g.name;
				return false;
			}
			used[ (size_t)l ] = true;
		}
	}
	return true;
}

bool LpackFile::Open( const std::string& path, int maxLayers, std::string& error )
{
	Close();
	info = LpackInfo();

	fd = ::open( path.c_str(), O_RDONLY );
	if( fd < 0 )
	{
		error = "cannot open file";
		return false;
	}
	char header[ kHeaderMax ];
	ssize_t got = ::pread( fd, header, sizeof( header ), 0 );
	if( got <= 0 || !ParseHeader( header, (size_t)got, info, error ) )
	{
		if( error.empty() )
			error = "cannot read header";
		Close();
		return false;
	}
	if( (int)info.layers.size() > maxLayers )
	{
		error = "too many layers (max " + std::to_string( maxLayers ) + ")";
		Close();
		return false;
	}
	if( (uint64_t)info.layerBytes * (uint64_t)info.layers.size() > kMaxSceneBytes )
	{
		error = "scene too large (max 3 GiB of passes)";
		Close();
		return false;
	}
	// Meje v 64 bitih brez preliva: data_offset iz glave je lahko karkoli (pokvarjena datoteka),
	// podatki (najvec 3 GiB, preverjeno zgoraj) morajo v celoti lezati za njim v datoteki
	struct stat st;
	const uint64_t dataBytes = (uint64_t)info.layerBytes * (uint64_t)info.layers.size();
	if( fstat( fd, &st ) != 0 || st.st_size < 0 || (uint64_t)info.dataOffset > (uint64_t)st.st_size ||
		(uint64_t)st.st_size - (uint64_t)info.dataOffset < dataBytes )
	{
		error = "file is truncated";
		Close();
		return false;
	}
	for( std::vector< char >& s : slots )
		s.resize( info.layerBytes );
	::fcntl( fd, F_RDAHEAD, 1 );// zaporedno branje: jedro bere naprej

	cancel.store( false );
	failed.store( false );
	ready.store( 0 );
	consumed.store( 0 );
	worker = std::thread( &LpackFile::Prefetch, this );
	return true;
}

// Delovna nit: sloj i gre v medpomnilnik i % kSlots, ko ga GL nit sprosti. Beremo po 1 MB,
// da Close (cancel + join) na pocasnem disku ne caka na cel sloj.
void LpackFile::Prefetch()
{
	const size_t kChunk = (size_t)1 << 20;
	for( size_t i = 0; i < info.layers.size(); ++i )
	{
		while( (int)i - consumed.load( std::memory_order_acquire ) >= kSlots )
		{
			if( cancel.load( std::memory_order_relaxed ) )
				return;
			::usleep( 1000 );
		}
		char* dst        = slots[ i % kSlots ].data();
		const off_t base = (off_t)( info.dataOffset + i * info.layerBytes );
		size_t done      = 0;
		while( done < info.layerBytes )
		{
			if( cancel.load( std::memory_order_relaxed ) )
				return;
			const ssize_t got = ::pread( fd, dst + done, std::min( kChunk, info.layerBytes - done ), base + (off_t)done );
			if( got < 0 && errno == EINTR )
				continue;
			if( got <= 0 )
			{
				failed.store( true, std::memory_order_release );// napaka diska ali skrajsana datoteka
				return;
			}
			done += (size_t)got;
		}
		ready.store( (int)i + 1, std::memory_order_release );
	}
}

const void* LpackFile::LayerData( int layer ) const
{
	return slots[ layer % kSlots ].data();
}

void LpackFile::Close()
{
	cancel.store( true );
	if( worker.joinable() )
		worker.join();
	if( fd >= 0 )
	{
		::close( fd );
		fd = -1;
	}
	for( std::vector< char >& s : slots )
		std::vector< char >().swap( s );// pomnilnik res vrnemo
	ready.store( 0 );
	consumed.store( 0 );
}

}// namespace lpm
