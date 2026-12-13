#include "SceneCache.h"

#include <OpenGL/OpenGL.h>

#include <memory>
#include <sys/stat.h>

namespace lpm
{
static std::mutex g_cacheMutex;
static std::vector< std::unique_ptr< SharedScene > > g_scenes;
// Samo za test (lpm_harness, prek dlsym): najvec toliko slojev na sceno gre na GPU (-1 = brez meje).
// Arena tega ne klice; bere se samo med nalaganjem (Pump), ne v vroci poti.
static std::atomic< int > g_testHoldLayers{ -1 };

static void* CurrentShareGroup()
{
	CGLContextObj ctx = CGLGetCurrentContext();
	return ctx ? (void*)CGLGetShareGroup( ctx ) : nullptr;
}

uint64_t SceneCache::FileSignature( const std::string& path )
{
	struct stat st;
	if( ::stat( path.c_str(), &st ) != 0 )
		return 0;
	uint64_t h = 1469598103934665603ull;// FNV-1a cez cas spremembe, velikost in inode
	const uint64_t parts[] = { (uint64_t)st.st_mtimespec.tv_sec, (uint64_t)st.st_mtimespec.tv_nsec, (uint64_t)st.st_size, (uint64_t)st.st_ino };
	for( uint64_t v : parts )
		for( int i = 0; i < 8; ++i )
		{
			h ^= ( v >> ( i * 8 ) ) & 0xFF;
			h *= 1099511628211ull;
		}
	return h ? h : 1;
}

SharedScene* SceneCache::Acquire( const std::string& path, int maxLayers, std::string& error )
{
	void* group        = CurrentShareGroup();
	const uint64_t sig = FileSignature( path );
	std::lock_guard< std::mutex > lock( g_cacheMutex );
	for( auto& s : g_scenes )
	{
		// ista pot, a nov izvoz iz Blenderja (drug podpis) = nova scena; staro obdrzijo
		// instance, ki jo se uporabljajo, dokler je ne spustijo
		if( s->path == path && s->sig == sig && s->shareGroup == group && !s->Failed() )
		{
			++s->refs;
			return s.get();
		}
	}

	std::unique_ptr< SharedScene > s( new SharedScene() );
	if( !s->file.Open( path, maxLayers, error ) )
		return nullptr;
	const LpackInfo& info = s->file.Info();
	s->path               = path;
	s->sig                = sig;
	s->shareGroup         = group;
	s->refs               = 1;
	s->width              = info.width;
	s->height             = info.height;
	s->layers             = (int)info.layers.size();
	s->groups             = info.groups;

	// Ena tekstura za vse passe; prostor rezerviramo enkrat (immutable storage),
	// podatke posiljamo po slojih, da noben frame ne zastane
	glGenTextures( 1, &s->tex );
	glBindTexture( GL_TEXTURE_2D_ARRAY, s->tex );
	glTexParameteri( GL_TEXTURE_2D_ARRAY, GL_TEXTURE_MIN_FILTER, GL_LINEAR );
	glTexParameteri( GL_TEXTURE_2D_ARRAY, GL_TEXTURE_MAG_FILTER, GL_LINEAR );
	glTexParameteri( GL_TEXTURE_2D_ARRAY, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE );
	glTexParameteri( GL_TEXTURE_2D_ARRAY, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE );
	glTexParameteri( GL_TEXTURE_2D_ARRAY, GL_TEXTURE_MAX_LEVEL, 0 );
	// Napake, ki jih je pustil host, poberemo prej, da preverimo samo nasa alokacija (hladna pot)
	for( int i = 0; i < 16 && glGetError() != GL_NO_ERROR; ++i )
		;
	glTexImage3D( GL_TEXTURE_2D_ARRAY, 0, GL_RGB9_E5, s->width, s->height, s->layers, 0, GL_RGB, GL_UNSIGNED_INT_5_9_9_9_REV, nullptr );
	const GLenum allocErr = glGetError();
	glBindTexture( GL_TEXTURE_2D_ARRAY, 0 );
	if( allocErr != GL_NO_ERROR )
	{
		glDeleteTextures( 1, &s->tex );
		s->tex = 0;
		error  = allocErr == GL_OUT_OF_MEMORY ? "not enough GPU memory for this scene" : "texture allocation failed";
		return nullptr;
	}

	g_scenes.push_back( std::move( s ) );
	return g_scenes.back().get();
}

void SceneCache::Release( SharedScene* scene )
{
	if( !scene )
		return;
	std::lock_guard< std::mutex > lock( g_cacheMutex );
	if( --scene->refs > 0 )
		return;
	scene->file.Close();
	if( scene->tex )
		glDeleteTextures( 1, &scene->tex );
	for( size_t i = 0; i < g_scenes.size(); ++i )
	{
		if( g_scenes[ i ].get() == scene )
		{
			g_scenes.erase( g_scenes.begin() + (long)i );
			break;
		}
	}
}

bool SceneCache::Pump( SharedScene* scene )
{
	std::unique_lock< std::mutex > lock( scene->uploadMutex, std::try_to_lock );
	if( !lock.owns_lock() )
		return false;// druga instanca ravno nalaga, ne cakamo
	if( scene->Ready() )
		return true;
	const int hold = g_testHoldLayers.load( std::memory_order_relaxed );
	if( scene->file.Failed() || scene->uploaded >= scene->file.LayersReady() || ( hold >= 0 && scene->uploaded >= hold ) )
		return false;// sloj se ni prebran (disk) ali branje ni uspelo (klicatelj preveri Failed)
	glBindTexture( GL_TEXTURE_2D_ARRAY, scene->tex );
	glPixelStorei( GL_UNPACK_ALIGNMENT, 4 );
	glTexSubImage3D( GL_TEXTURE_2D_ARRAY, 0, 0, 0, scene->uploaded, scene->width, scene->height, 1, GL_RGB,
					 GL_UNSIGNED_INT_5_9_9_9_REV, scene->file.LayerData( scene->uploaded ) );
	glBindTexture( GL_TEXTURE_2D_ARRAY, 0 );
	++scene->uploaded;
	scene->file.Consumed( scene->uploaded );// GL je podatke ze kopiral: medpomnilnik je prost
	if( scene->Ready() )
	{
		scene->file.Close();// vse je na GPU: datoteko zapremo, medpomnilnika sprostimo
		return true;
	}
	return false;
}

}// namespace lpm

// Testni kljuc (glej g_testHoldLayers): zadrzi napredek nalaganja, da harness preveri log "no progress"
extern "C" __attribute__( ( visibility( "default" ) ) ) void LpmTestHoldLoad( int maxLayers )
{
	lpm::g_testHoldLayers.store( maxLayers, std::memory_order_relaxed );
}
