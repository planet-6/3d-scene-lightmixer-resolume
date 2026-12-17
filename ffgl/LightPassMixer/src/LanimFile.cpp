#include "LanimFile.h"

#include <CommonCrypto/CommonDigest.h>

#include <algorithm>
#include <cerrno>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <map>
#include <sstream>
#include <sys/stat.h>
#include <unistd.h>

namespace lpm
{
static const size_t kAlign     = 4096;
static const size_t kHeaderMax = 65536;

// Celo stevilo brez odvecnih znakov (pokvarjena glava ne sme tiho dati 0)
static bool ToInt( const std::string& s, long long lo, long long hi, long long& out )
{
	if( s.empty() )
		return false;
	char* end = nullptr;
	errno     = 0;
	const long long v = std::strtoll( s.c_str(), &end, 10 );
	if( errno || !end || *end != 0 || v < lo || v > hi )
		return false;
	out = v;
	return true;
}

static bool ToFloat( const std::string& s, float& out )
{
	if( s.empty() )
		return false;
	char* end = nullptr;
	errno     = 0;
	const float v = std::strtof( s.c_str(), &end );
	if( errno || !end || *end != 0 || !std::isfinite( v ) )
		return false;
	out = v;
	return true;
}

static uint32_t Le32( const uint8_t* p )
{
	return (uint32_t)p[ 0 ] | ( (uint32_t)p[ 1 ] << 8 ) | ( (uint32_t)p[ 2 ] << 16 ) | ( (uint32_t)p[ 3 ] << 24 );
}

static uint64_t Le64( const uint8_t* p )
{
	return (uint64_t)Le32( p ) | ( (uint64_t)Le32( p + 4 ) << 32 );
}

static uint32_t Be32( const uint8_t* p )
{
	return ( (uint32_t)p[ 0 ] << 24 ) | ( (uint32_t)p[ 1 ] << 16 ) | ( (uint32_t)p[ 2 ] << 8 ) | (uint32_t)p[ 3 ];
}

std::string LanimFile::Sha256Hex( const uint8_t* p, size_t n )
{
	unsigned char md[ CC_SHA256_DIGEST_LENGTH ];
	CC_SHA256_CTX c;
	CC_SHA256_Init( &c );
	while( n > 0 )
	{
		const CC_LONG k = (CC_LONG)std::min( n, (size_t)1 << 30 );
		CC_SHA256_Update( &c, p, k );
		p += k;
		n -= k;
	}
	CC_SHA256_Final( md, &c );
	return HexDigest( md );
}

std::string LanimFile::HexDigest( const unsigned char* md )
{
	static const char* hx = "0123456789abcdef";
	std::string s( 64, '0' );
	for( int i = 0; i < CC_SHA256_DIGEST_LENGTH; ++i )
	{
		s[ 2 * i ]     = hx[ md[ i ] >> 4 ];
		s[ 2 * i + 1 ] = hx[ md[ i ] & 15 ];
	}
	return s;
}

bool LanimFile::Open( const std::string& path, std::string& error )
{
	Close();
	const int fd = ::open( path.c_str(), O_RDONLY );
	if( fd < 0 )
	{
		error = "cannot open file";
		return false;
	}
	struct stat st;
	if( fstat( fd, &st ) != 0 || st.st_size <= 0 || (uint64_t)st.st_size > kMaxFileBytes )
	{
		::close( fd );
		error = "bad file size";
		return false;
	}
	data.resize( (size_t)st.st_size );
	size_t done = 0;
	while( done < data.size() )
	{
		const ssize_t got = ::pread( fd, data.data() + done, std::min( (size_t)1 << 20, data.size() - done ), (off_t)done );
		if( got < 0 && errno == EINTR )
			continue;
		if( got <= 0 )
			break;
		done += (size_t)got;
	}
	::close( fd );
	if( done != data.size() )
	{
		Close();
		error = "read error";
		return false;
	}
	if( !Parse( error ) )
	{
		Close();
		return false;
	}
	return true;
}

void LanimFile::Close()
{
	std::vector< uint8_t >().swap( data );
	std::vector< Span >().swap( frames );
	info        = LanimInfo();
	headerBytes = 0;
	for( Span& s : params )
		s = Span();
}

bool LanimFile::Parse( std::string& error )
{
	const size_t hmax = std::min( data.size(), kHeaderMax );
	const char* text  = (const char*)data.data();
	static const char kMagic[] = "LANIM1\n";
	if( hmax < sizeof( kMagic ) - 1 || std::memcmp( text, kMagic, sizeof( kMagic ) - 1 ) != 0 )
	{
		error = "not a LANIM1 file";
		return false;
	}
	// Glava je ASCII do vrstice "end"
	size_t endPos = std::string::npos;
	for( size_t i = 0; i + 4 < hmax; ++i )
		if( text[ i ] == '\n' && std::memcmp( text + i + 1, "end\n", 4 ) == 0 )
		{
			endPos = i + 1;
			break;
		}
	if( endPos == std::string::npos )
	{
		error = "header without end";
		return false;
	}
	for( size_t i = 0; i < endPos; ++i )
		if( (unsigned char)text[ i ] > 126 || ( text[ i ] < 32 && text[ i ] != '\n' ) )
		{
			error = "header is not ASCII text";
			return false;
		}
	// SHA-256 glave (do vkljucno "end\n") z vrednostjo header_sha256 zamenjano z nicami: pokvarjena stevilka
	// (emax, peak, pravokotnik), ki bi se prebrala, ne sme tiho spremeniti slike
	{
		std::string head( text, endPos + 4 );
		const size_t k = head.find( "\nheader_sha256 " );
		if( k == std::string::npos || k + 15 + 64 > head.size() )
		{
			error = "missing header_sha256";
			return false;
		}
		const std::string want = head.substr( k + 15, 64 );
		head.replace( k + 15, 64, std::string( 64, '0' ) );
		if( Sha256Hex( (const uint8_t*)head.data(), head.size() ) != want )
		{
			error = "header checksum mismatch (file is damaged)";
			return false;
		}
	}
	std::map< std::string, std::string > kv;
	std::vector< std::string > entryLines;
	{
		std::istringstream in( std::string( text, endPos ) );
		std::string line;
		std::getline( in, line );// LANIM1
		while( std::getline( in, line ) )
		{
			const size_t sp = line.find( ' ' );
			const std::string key = line.substr( 0, sp );
			const std::string val = sp == std::string::npos ? std::string() : line.substr( sp + 1 );
			if( key == "entry" )
				entryLines.push_back( val );
			else if( !key.empty() )
			{
				if( kv.count( key ) )
				{
					error = "duplicate key " + key;
					return false;
				}
				kv[ key ] = val;
			}
		}
	}
	auto need = [&]( const char* k, long long lo, long long hi, long long& v ) -> bool {
		auto it = kv.find( k );
		if( it == kv.end() || !ToInt( it->second, lo, hi, v ) )
		{
			error = std::string( "missing or bad " ) + k;
			return false;
		}
		return true;
	};
	auto needStr = [&]( const char* k, const char* want ) -> bool {
		auto it = kv.find( k );
		if( it == kv.end() || it->second != want )
		{
			error = std::string( "unsupported " ) + k;
			return false;
		}
		return true;
	};
	long long version, hb, fileBytes, lw, lh, ll, ldb, nfr, fps, chroma, bits, po, pb, io, dof, db, ne;
	if( !need( "version", 0, 1000, version ) )
		return false;
	if( version != 1 )
	{
		error = "unsupported version " + std::to_string( version );
		return false;
	}
	if( !need( "header_bytes", (long long)kAlign, (long long)kHeaderMax, hb ) || !need( "file_bytes", 1, (long long)kMaxFileBytes, fileBytes ) ||
		!need( "lpack_width", 1, 8192, lw ) || !need( "lpack_height", 1, 8192, lh ) || !need( "lpack_layers", 1, 64, ll ) ||
		!need( "lpack_data_bytes", 1, 1LL << 40, ldb ) || !need( "frames", 3, kMaxFrames, nfr ) || !need( "fps", 1, 240, fps ) ||
		!need( "chroma", 420, 444, chroma ) || !need( "bit_depth", 10, 10, bits ) || !need( "params_offset", 0, fileBytes, po ) ||
		!need( "params_bytes", 1, 65536, pb ) || !need( "index_offset", 0, fileBytes, io ) || !need( "data_offset", 0, fileBytes, dof ) ||
		!need( "data_bytes", 1, fileBytes, db ) || !need( "entries", 1, kMaxEntries, ne ) )
		return false;
	if( !needStr( "codec", "hevc" ) || !needStr( "range", "full" ) || !needStr( "matrix", "bt709" ) || !needStr( "curve", "gamma2.4" ) )
		return false;
	if( chroma != 420 && chroma != 444 )
	{
		error = "unsupported chroma";
		return false;
	}
	if( hb % (long long)kAlign != 0 || (size_t)hb < endPos + 4 )
	{
		error = "bad header_bytes";
		return false;
	}
	if( (size_t)fileBytes != data.size() )
	{
		error = "file is truncated or has extra bytes";
		return false;
	}
	float dz = 0.0f;
	if( !kv.count( "dead_zone" ) || !ToFloat( kv[ "dead_zone" ], dz ) || dz < 0.0f || dz > 8.0f )
	{
		error = "missing or bad dead_zone";
		return false;
	}
	{
		std::istringstream a( kv[ "atlas" ] );
		std::string sw, sh, extra;
		long long aw = 0, ah = 0;
		if( !( a >> sw >> sh ) || ( a >> extra ) || !ToInt( sw, 16, 8192, aw ) || !ToInt( sh, 16, 8192, ah ) || ( aw & 1 ) || ( ah & 1 ) )
		{
			error = "missing or bad atlas";
			return false;
		}
		info.atlasW = (int)aw;
		info.atlasH = (int)ah;
	}
	auto shaOk = []( const std::string& s ) {
		if( s.size() != 64 )
			return false;
		for( char c : s )
			if( !( ( c >= '0' && c <= '9' ) || ( c >= 'a' && c <= 'f' ) ) )
				return false;
		return true;
	};
	if( !shaOk( kv[ "lpack_sha256" ] ) || !shaOk( kv[ "body_sha256" ] ) )
	{
		error = "missing or bad sha256";
		return false;
	}
	// Odseki telesa: za glavo, v datoteki, brez prekrivanja (parametri, indeks, slicice)
	const uint64_t F = (uint64_t)fileBytes;
	const uint64_t indexBytes = (uint64_t)nfr * 16;
	if( (uint64_t)po < (uint64_t)hb || (uint64_t)po + (uint64_t)pb > (uint64_t)io || (uint64_t)io + indexBytes > (uint64_t)dof ||
		(uint64_t)dof + (uint64_t)db != F )
	{
		error = "bad section offsets";
		return false;
	}
	if( Sha256Hex( data.data() + hb, data.size() - (size_t)hb ) != kv[ "body_sha256" ] )
	{
		error = "body checksum mismatch (file is damaged)";
		return false;
	}
	// Parametri: VPS, SPS, PPS (uint32 LE dolzina + NAL), natanko params_bytes
	{
		size_t o = (size_t)po;
		const size_t pend = (size_t)( po + pb );
		static const int kTypes[ 3 ] = { 32, 33, 34 };
		for( int i = 0; i < 3; ++i )
		{
			if( o + 4 > pend )
			{
				error = "bad parameter sets";
				return false;
			}
			const uint32_t n = Le32( data.data() + o );
			if( n < 2 || o + 4 + n > pend || ( ( data[ o + 4 ] >> 1 ) & 0x3F ) != kTypes[ i ] )
			{
				error = "bad parameter sets";
				return false;
			}
			params[ i ].off  = o + 4;
			params[ i ].size = n;
			o += 4 + n;
		}
		if( o != pend )
		{
			error = "bad parameter sets";
			return false;
		}
	}
	// Indeks slicic: vsaka v odseku slicic, NAL enote z dolzino tocno zapolnijo slicico, samo VCL
	frames.resize( (size_t)nfr );
	for( long long t = 0; t < nfr; ++t )
	{
		const uint8_t* e    = data.data() + io + t * 16;
		const uint64_t off  = Le64( e );
		const uint64_t size = Le32( e + 8 );
		// off > F najprej: off + size bi se pri off blizu 2^64 prelil pod F
		if( off < (uint64_t)dof || size < 7 || off > (uint64_t)F || size > (uint64_t)F - off )
		{
			error = "bad frame index";
			return false;
		}
		uint64_t o = off;
		while( o < off + size )
		{
			if( o + 4 > off + size )
			{
				error = "bad frame data";
				return false;
			}
			const uint32_t n = Be32( data.data() + o );
			if( n < 3 || o + 4 + n > off + size || ( ( data[ o + 4 ] >> 1 ) & 0x3F ) >= 32 )
			{
				error = "bad frame data";
				return false;
			}
			o += 4 + n;
		}
		frames[ (size_t)t ].off  = (size_t)off;
		frames[ (size_t)t ].size = (size_t)size;
	}
	// Vnosi
	if( (long long)entryLines.size() != ne )
	{
		error = "entry count mismatch";
		return false;
	}
	const bool sub = chroma == 420;
	std::map< std::string, int > rectsPerLayer;
	std::map< std::string, std::pair< float, float > > curve;// sloj -> emax, peak (enako za vse core vnose sloja)
	for( const std::string& l : entryLines )
	{
		std::istringstream in( l );
		std::string f[ 12 ];
		for( std::string& x : f )
			in >> x;
		std::string name;
		in >> std::ws;
		std::getline( in, name );
		LanimEntry E;
		long long v[ 8 ];
		const char* ints[] = { f[ 1 ].c_str(), f[ 2 ].c_str(), f[ 4 ].c_str(), f[ 5 ].c_str(), f[ 6 ].c_str(), f[ 7 ].c_str(), f[ 8 ].c_str(), f[ 9 ].c_str() };
		bool ok = ( f[ 0 ] == "core" || f[ 0 ] == "ratio" ) && !name.empty();
		for( int i = 0; ok && i < 8; ++i )
			ok = ToInt( ints[ i ], 0, 16384, v[ i ] );
		ok = ok && ToFloat( f[ 3 ], E.scale ) && ToFloat( f[ 10 ], E.emax ) && ToFloat( f[ 11 ], E.peak );
		if( !ok )
		{
			error = "bad entry: " + l.substr( 0, 80 );
			return false;
		}
		E.kind  = f[ 0 ] == "core" ? LANIM_CORE : LANIM_RATIO;
		E.ox    = (int)v[ 0 ];
		E.oy    = (int)v[ 1 ];
		E.rx    = (int)v[ 2 ];
		E.ry    = (int)v[ 3 ];
		E.rw    = (int)v[ 4 ];
		E.rh    = (int)v[ 5 ];
		E.ax    = (int)v[ 6 ];
		E.ay    = (int)v[ 7 ];
		E.layer = name;
		const bool even = !sub || ( ( E.rx | E.ry | E.rw | E.rh | E.ax | E.ay ) & 1 ) == 0;
		if( E.scale <= 0.0f || E.scale > 8.0f || E.rw < 2 || E.rh < 2 || E.ax + E.rw > info.atlasW || E.ay + E.rh > info.atlasH || !even ||
			E.ox >= lw || E.oy >= lh || !( E.emax > 0.0f ) || ( E.kind == LANIM_CORE ? !( E.peak > 0.0f ) : E.peak != 0.0f ) )
		{
			error = "entry out of range: " + l.substr( 0, 80 );
			return false;
		}
		if( ++rectsPerLayer[ name + ( E.kind == LANIM_CORE ? "\n0" : "\n1" ) ] > kMaxRectsPerLayer )
		{
			error = "too many rectangles for layer " + name;
			return false;
		}
		if( E.kind == LANIM_CORE )
		{
			auto it = curve.find( name );
			if( it == curve.end() )
				curve[ name ] = { E.emax, E.peak };
			else if( it->second.first != E.emax || it->second.second != E.peak )
			{
				error = "inconsistent curve for layer " + name;
				return false;
			}
		}
		info.entries.push_back( E );
	}
	// razmerje sme imeti samo animiran sloj (z vnosom core)
	for( const LanimEntry& E : info.entries )
		if( E.kind == LANIM_RATIO && !curve.count( E.layer ) )
		{
			error = "ratio without core entry for layer " + E.layer;
			return false;
		}
	info.frames         = (int)nfr;
	info.fps            = (int)fps;
	info.chroma         = (int)chroma;
	info.deadZone       = dz;
	info.profile        = kv[ "profile" ];
	info.lpackWidth     = (int)lw;
	info.lpackHeight    = (int)lh;
	info.lpackLayers    = (int)ll;
	info.lpackDataBytes = (uint64_t)ldb;
	info.lpackSha256    = kv[ "lpack_sha256" ];
	headerBytes         = (size_t)hb;
	return true;
}

const uint8_t* LanimFile::Param( int i, size_t& bytes ) const
{
	bytes = params[ i ].size;
	return data.data() + params[ i ].off;
}

const uint8_t* LanimFile::Frame( int i, size_t& bytes ) const
{
	bytes = frames[ (size_t)i ].size;
	return data.data() + frames[ (size_t)i ].off;
}

bool LanimFile::CheckLpack( const LpackInfo& lp, std::string& error ) const
{
	if( lp.width != info.lpackWidth || lp.height != info.lpackHeight || (int)lp.layers.size() != info.lpackLayers ||
		(uint64_t)lp.layerBytes * lp.layers.size() != info.lpackDataBytes )
	{
		error = "does not match the .lpack (size or layer count)";
		return false;
	}
	for( const LanimEntry& E : info.entries )
		if( std::find( lp.layers.begin(), lp.layers.end(), E.layer ) == lp.layers.end() )
		{
			error = "layer " + E.layer + " is not in the .lpack";
			return false;
		}
	return true;
}

bool LanimFile::VerifyLpackData( const std::string& lpackPath, const LpackInfo& lp, const std::atomic< bool >* cancel, std::string& error ) const
{
	const int fd = ::open( lpackPath.c_str(), O_RDONLY );
	if( fd < 0 )
	{
		error = "cannot open the .lpack";
		return false;
	}
	std::vector< uint8_t > buf( (size_t)4 << 20 );
	CC_SHA256_CTX c;
	CC_SHA256_Init( &c );
	uint64_t left = info.lpackDataBytes;
	off_t pos     = (off_t)lp.dataOffset;
	bool ok       = true;
	while( left > 0 && ok )
	{
		if( cancel && cancel->load( std::memory_order_relaxed ) )
		{
			error = "cancelled";
			ok    = false;
			break;
		}
		const ssize_t got = ::pread( fd, buf.data(), (size_t)std::min< uint64_t >( left, buf.size() ), pos );
		if( got < 0 && errno == EINTR )
			continue;
		if( got <= 0 )
		{
			error = "cannot read the .lpack";
			ok    = false;
			break;
		}
		CC_SHA256_Update( &c, buf.data(), (CC_LONG)got );
		left -= (uint64_t)got;
		pos += got;
	}
	::close( fd );
	if( !ok )
		return false;
	unsigned char md[ CC_SHA256_DIGEST_LENGTH ];
	CC_SHA256_Final( md, &c );
	if( HexDigest( md ) != info.lpackSha256 )
	{
		error = "belongs to a different .lpack (pixel checksum mismatch)";
		return false;
	}
	return true;
}

}// namespace lpm
